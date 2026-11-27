"""Replayed code must take its time from the injected clock, never from the wall.

A static scan (nothing is imported or executed): any call to datetime.now, datetime.utcnow, time.time or
date.today in a replayed module fails, unless the enclosing function is listed in ALLOWED with a reason.
"""

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]

REPLAYED = [
    "app/agents/pod.py",
    "app/agents/guardian.py",
    "app/agents/executor.py",
    "app/agents/analyst.py",
    "app/agents/base.py",
    "app/agents/debate.py",
    "app/agents/memory.py",
    "app/agents/strategist.py",
    "app/agents/streams.py",
    "app/agents/llm_router.py",
    "app/decisions/logger.py",
    "app/markets/calendar.py",
    "app/control/killswitch.py",
    "app/brokers/paper/adapter.py",
]

FORBIDDEN = {("datetime", "now"), ("datetime", "utcnow"), ("time", "time"), ("date", "today")}

# (file, enclosing function) -> why a wall-clock read is acceptable there
ALLOWED = {
    ("app/agents/guardian.py", "run"): "fallback when context.now is None (callers outside the pod)",
    ("app/agents/executor.py", "run"): "fallback when context.now is None (callers outside the pod)",
    ("app/agents/pod.py", "__init__"): "the default clock when none is injected",
    ("app/decisions/logger.py", "__init__"): "the default clock when none is injected",
    ("app/agents/memory.py", "end_of_session_review"): "report-only date label, not a decision input",
}


def wall_clock_calls(path: Path):
    """Return (function, line, call) for each forbidden call; function is the innermost def, or <module>."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            owner_name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", None)
            if (owner_name, node.func.attr) in FORBIDDEN:
                found.append((function, node.lineno, f"{owner_name}.{node.func.attr}"))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return found


def test_replayed_modules_never_read_wall_time():
    offenders = []
    used = set()
    for relative in REPLAYED:
        for function, line, call in wall_clock_calls(BACKEND / relative):
            if (relative, function) in ALLOWED:
                used.add((relative, function))
            else:
                offenders.append(f"{relative}:{line} {call}() in {function}()")
    assert not offenders, "wall-clock reads in replayed code:\n" + "\n".join(offenders)
    assert used == set(ALLOWED), f"stale ALLOWED entries: {sorted(set(ALLOWED) - used)}"


def test_the_scan_catches_each_forbidden_call(tmp_path):
    source = tmp_path / "bad.py"
    source.write_text(
        "import time, datetime\n"
        "from datetime import date\n"
        "def f():\n"
        "    datetime.datetime.now(); datetime.datetime.utcnow(); time.time(); date.today()\n"
    )
    assert [c for _, _, c in wall_clock_calls(source)] == [
        "datetime.now", "datetime.utcnow", "time.time", "date.today",
    ]


def _harness_imports(path: Path) -> list[tuple[int, str]]:
    """Line number and module of each import of the harness package in a module."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names if alias.name.split(".")[0] == "harness"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "harness":
            found.append((node.lineno, node.module))
    return found


# The one exception: the signal wing records and times what it sees with the harness's event store and clock
# (design 6.2). Only these two modules, named in full, and only from files under app/signals.
SIGNALS_MAY_IMPORT = {"harness.clock", "harness.store"}


def _forbidden_harness_imports(backend: Path) -> list[str]:
    offenders = []
    for path in sorted((backend / "app").rglob("*.py")):
        relative = path.relative_to(backend)
        in_signals = relative.parts[:2] == ("app", "signals")
        offenders += [
            f"{relative.as_posix()}:{line} {module}"
            for line, module in _harness_imports(path)
            if not (in_signals and module in SIGNALS_MAY_IMPORT)
        ]
    return offenders


def test_production_code_never_imports_the_harness():
    offenders = _forbidden_harness_imports(BACKEND)
    assert not offenders, "app imports the eval package:\n" + "\n".join(offenders)


def test_the_import_scan_catches_both_import_forms(tmp_path):
    source = tmp_path / "bad.py"
    source.write_text("import harness.clock\nfrom harness.clock import Clock\nfrom app import harness_like\n")

    assert _harness_imports(source) == [(1, "harness.clock"), (2, "harness.clock")]


def test_only_the_signal_wing_may_import_the_harness_clock_and_store(tmp_path):
    allowed = "import harness.clock\nfrom harness.store import EventStore\n"
    files = {
        "app/signals/allowed.py": allowed,
        "app/signals/deeper/allowed.py": allowed,
        "app/signals/bad.py": "import harness\nfrom harness import store\nimport harness.replay\n"
                              "from harness.gates import x\nimport harness.store.inner\n",
        "app/signals.py": "import harness.clock\n",
        "app/signals_old/bad.py": "from harness.store import EventStore\n",
        "app/agents/signals/bad.py": "from harness.clock import Clock\n",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    assert sorted(_forbidden_harness_imports(tmp_path)) == [
        "app/agents/signals/bad.py:1 harness.clock",
        "app/signals.py:1 harness.clock",
        "app/signals/bad.py:1 harness",
        "app/signals/bad.py:2 harness",
        "app/signals/bad.py:3 harness.replay",
        "app/signals/bad.py:4 harness.gates",
        "app/signals/bad.py:5 harness.store.inner",
        "app/signals_old/bad.py:1 harness.store",
    ]
