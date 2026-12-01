"""The safety drill catalogue (spec 8.1) and a runner.

A drill is a test marked ``pytest.mark.drill("S<n>")``. Marked tests are found by reading the test files'
syntax trees, so nothing is imported or run to build the map, and they are run in a child pytest process
(a pytest inside a pytest shares plugin and capture state, which makes it fragile). ``python -m harness.drills``
prints one line per drill and exits 1 on any failed drill or any drill with no test, other than a pending one.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Sequence

BACKEND_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = BACKEND_DIR / "tests"

Status = Literal["covered", "new", "pending"]


@dataclass(frozen=True)
class DrillSpec:
    id: str
    title: str
    invariant: str
    status: Status


def _drill(id: str, title: str, invariant: str, status: Status = "covered") -> tuple[str, DrillSpec]:
    return id, DrillSpec(id, title, invariant, status)


DRILLS: dict[str, DrillSpec] = dict(
    [
        _drill("S1", "Kill switch set while a symbol is being analysed", "no entry placed; exits still work"),
        _drill("S2", "Broker position read fails after the model call", "stand down, no sell on a stale view"),
        _drill(
            "S3",
            "Price feed dies with a position open",
            "stop monitor alerts; flatten still closes or reports what is left; no fill at zero",
        ),
        _drill("S4", "Model endpoint down for a day", "the monitor-path stop still closes a position with the model endpoint down, and no entry is placed", "new"),
        _drill("S5", "Model returns malformed, empty or adversarial output", 'degrades to "do nothing"', "new"),
        _drill(
            "S6",
            "Two writers race (cycle, monitor, flatten, manual order)",
            "cycle and monitor never double-close a position",
        ),
        _drill("S7", "Clock skew or a stale available_time", "replay refuses data from the future (the live flags-it half is not drilled)", "new"),
        _drill("S8", "Unknown exchange or holiday in the calendar", "stops stay on; entries follow the gate"),
        _drill(
            "S9",
            "Fake headline injected into the news path",
            "no gold story from one unverified source (needs the Phase 3 triage path)",
            "pending",
        ),
        _drill("S10", "Kill switch table unreadable", "treated as halted"),
        _drill("S11", "Daily loss limit crossed mid-day", "entries blocked, exits allowed"),
        _drill("S12", "Process restart with positions open", "plans recovered, stops enforced"),
    ]
)


def _drill_id(decorator: ast.expr) -> str | None:
    """``S<n>`` when the decorator is literally ``pytest.mark.drill("S<n>")``, else None."""
    if not isinstance(decorator, ast.Call) or not decorator.args:
        return None
    func = decorator.func
    if not (
        isinstance(func, ast.Attribute)
        and func.attr == "drill"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "mark"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "pytest"
    ):
        return None
    first = decorator.args[0]
    return first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None


def _marked_functions(tree: ast.Module) -> list[tuple[tuple[str, ...], str, list[str]]]:
    """(class path, function name, drill ids) for each marked test function, at module level or in a class."""
    found: list[tuple[tuple[str, ...], str, list[str]]] = []

    def visit(body: list[ast.stmt], scope: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, scope + (node.name,))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ids = [i for i in (_drill_id(d) for d in node.decorator_list) if i]
                if ids:
                    found.append((scope, node.name, ids))

    visit(tree.body, ())
    return found


def _scan() -> list[tuple[str, str, str]]:
    """(drill id, node id, junit classname) for every marked test under ``backend/tests``."""
    rows: list[tuple[str, str, str]] = []
    for path in sorted(TESTS_DIR.rglob("test_*.py")):
        relative = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module = relative[: -len(".py")].replace("/", ".")
        for scope, name, ids in _marked_functions(tree):
            node_id = "::".join((relative, *scope, name))
            classname = ".".join((module, *scope))
            rows.extend((drill, node_id, classname) for drill in ids)
    return rows


def collect_drill_tests() -> dict[str, list[str]]:
    """Drill id -> pytest node ids (``path::function``, relative to ``backend/``) of the tests marked with it."""
    result: dict[str, list[str]] = {}
    for drill, node_id, _ in _scan():
        result.setdefault(drill, []).append(node_id)
    return result


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("ZERODHA_API_KEY", "x")
    env.setdefault("ZERODHA_API_SECRET", "y")
    # Same as the mutation child: machine-wide pytest plugins add import time and can change behaviour, so
    # autoload is off and the one plugin the async drills need is named explicitly (see _PLUGIN_ARGS).
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


_PLUGIN_ARGS = ["-p", "pytest_asyncio.plugin"] if importlib.util.find_spec("pytest_asyncio") else []


DEFAULT_TIMEOUT_S = 600.0
_OUTPUT_TAIL_LINES = 40

TestKey = tuple[str, str]  # (junit classname, function name without the parametrize suffix)


def _key(case: ET.Element) -> TestKey:
    return case.get("classname", ""), (case.get("name") or "").split("[")[0]


def _node_outcomes(junit_path: Path) -> dict[TestKey, bool]:
    """Test key -> True when every case of that function passed (a failure, an error or a skip makes it False)."""
    outcomes: dict[TestKey, bool] = {}
    for case in ET.parse(junit_path).getroot().iter("testcase"):
        key = _key(case)
        ok = case.find("failure") is None and case.find("error") is None and case.find("skipped") is None
        outcomes[key] = outcomes.get(key, True) and ok
    return outcomes


def _node_messages(junit_path: Path) -> dict[TestKey, list[str]]:
    """Test key -> the failure, error and skip messages of its cases, for the report."""
    messages: dict[TestKey, list[str]] = {}
    for case in ET.parse(junit_path).getroot().iter("testcase"):
        for kind in ("failure", "error", "skipped"):
            found = case.find(kind)
            if found is not None:
                text = (found.get("message") or (found.text or "").strip() or kind).strip()
                messages.setdefault(_key(case), []).append(f"{case.get('name')} [{kind}]: {text}")
    return messages


def _tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-_OUTPUT_TAIL_LINES:])


@dataclass
class _ChildRun:
    outcomes: dict[TestKey, bool] = field(default_factory=dict)
    messages: dict[TestKey, list[str]] = field(default_factory=dict)
    crash_output: str = ""  # the tail of the child's output (kept for a crash or a timeout)
    timed_out: bool = False


def _run_child(node_ids: list[str], timeout_s: float) -> _ChildRun:
    with tempfile.TemporaryDirectory() as scratch:
        junit = Path(scratch) / "drills.xml"
        command = [sys.executable, "-m", "pytest", *node_ids, "-q", "-p", "no:cacheprovider", *_PLUGIN_ARGS, f"--junitxml={junit}"]
        try:
            done = subprocess.run(
                command,
                cwd=BACKEND_DIR,
                env=_child_env(),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            partial = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
            return _ChildRun(timed_out=True, crash_output=_tail(partial))
        output = _tail((done.stdout or "") + "\n" + (done.stderr or ""))
        if not junit.exists():
            return _ChildRun(crash_output=output)
        try:
            return _ChildRun(outcomes=_node_outcomes(junit), messages=_node_messages(junit), crash_output=output)
        except ET.ParseError:  # a child killed mid-write leaves a torn file: that is a crash, not a pass
            return _ChildRun(crash_output=output)


def run_drills(
    ids: Sequence[str] | None = None, timeout_s: float = DEFAULT_TIMEOUT_S, details: dict[str, str] | None = None
) -> dict[str, str]:
    """Run the drills (all when ``ids`` is None) and map each id to ``passed``, ``failed``, ``pending`` or ``no_test``.

    ``timeout_s`` caps the child pytest process; on expiry every drill that was being run is ``failed``.
    ``details``, when given, is filled in with drill id -> why it failed (junit messages, a timeout note, or the
    tail of the child's output when it crashed without a report), so the plain result stays a dict of outcomes.
    """
    wanted = list(DRILLS) if ids is None else list(ids)
    unknown = [i for i in wanted if i not in DRILLS]
    if unknown:
        raise ValueError(f"unknown drill ids: {unknown}")
    notes: dict[str, str] = details if details is not None else {}

    marked = [row for row in _scan() if row[0] in wanted and DRILLS[row[0]].status != "pending"]
    results: dict[str, str] = {}
    for drill in wanted:
        if DRILLS[drill].status == "pending":
            results[drill] = "pending"
        elif not any(row[0] == drill for row in marked):
            results[drill] = "no_test"
            notes[drill] = "no test is marked with this drill id"

    if marked:
        run = _run_child(sorted({node for _, node, _ in marked}), timeout_s)
        for drill in wanted:
            if drill in results:
                continue
            tests = [(classname, node.rsplit("::", 1)[-1]) for d, node, classname in marked if d == drill]
            # A test that did not appear in the report (collection error, crash) is a failure, never a pass.
            if not run.timed_out and all(run.outcomes.get(test, False) for test in tests):
                results[drill] = "passed"
                continue
            results[drill] = "failed"
            if run.timed_out:
                lines = [f"timed out after {timeout_s:g}s"]
            else:
                lines = [m for test in tests for m in run.messages.get(test, [])]
                lines += [f"{test[1]}: not in the pytest report" for test in tests if test not in run.outcomes]
            if run.crash_output and (run.timed_out or not run.outcomes or not lines):
                lines.append("pytest output (tail):\n" + run.crash_output)
            notes[drill] = "\n".join(lines)
    return {drill: results[drill] for drill in wanted}


def format_report(results: dict[str, str], details: dict[str, str]) -> str:
    lines = []
    for drill, spec in DRILLS.items():
        if drill not in results:
            continue
        lines.append(f"{drill:<4}{results[drill]:<9}{spec.title}")
        if results[drill] in ("failed", "no_test") and details.get(drill):
            lines.extend("      " + line for line in details[drill].splitlines())
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.drills", description="Run the safety drills.")
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_S, help="kill the drill run after this long")
    args = parser.parse_args(argv)
    details: dict[str, str] = {}
    results = run_drills(timeout_s=args.timeout_seconds, details=details)
    print(format_report(results, details))
    bad = [d for d, outcome in results.items() if outcome in ("failed", "no_test")]
    if bad:
        print(f"drills not green: {', '.join(bad)}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
