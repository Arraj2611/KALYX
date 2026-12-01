"""Mutation checks: break one safeguard in a copy of the tree and prove a named safety test notices.

A safety test that still passes with its safeguard deleted proves nothing. For each mutant the backend is
copied to a temporary directory, one snippet is replaced, and only the tests that must catch it are run
there. The real tree is never edited. ``python -m harness.mutation`` prints one line per mutant and exits 1
if any mutant survives (its test is too weak) or errors (the baseline failed, or the run timed out).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

BACKEND_DIR = Path(__file__).resolve().parent.parent
# Directories the tests need at import or run time. A missing one is skipped, so a small tree still works.
COPIED_DIRS = ("app", "harness", "tests", "config", "prompts")
DEFAULT_TIMEOUT = 600.0


@dataclass(frozen=True)
class Mutant:
    id: str
    file: str  # relative to backend/
    old: str  # must occur exactly once
    new: str
    must_fail: tuple[str, ...]  # pytest node ids, relative to backend/


@dataclass(frozen=True)
class MutantResult:
    mutant_id: str
    survived: bool
    failed_tests: tuple[str, ...]
    error: str | None


def _copy_backend(backend_dir: Path, workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    for name in COPIED_DIRS:
        source = backend_dir / name
        if source.is_dir():
            shutil.copytree(source, workdir / name, ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)


def _apply(mutant: Mutant, workdir: Path) -> None:
    path = workdir / mutant.file
    text = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in text
    normal = text.replace("\r\n", "\n")
    old = mutant.old.replace("\r\n", "\n")
    count = normal.count(old)
    if count != 1:
        raise ValueError(f"{mutant.id}: old snippet must occur exactly once in {mutant.file}, found {count}")
    mutated = normal.replace(old, mutant.new.replace("\r\n", "\n"))
    if crlf:
        mutated = mutated.replace("\n", "\r\n")
    path.write_bytes(mutated.encode("utf-8"))


def _pytest(nodes: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, tuple[str, ...], tuple[str, ...]]:
    """Run the nodes in cwd. Returns (exit code, FAILED node ids, ERROR node ids); the exit code is None on a timeout."""
    env = dict(os.environ)
    env.setdefault("ZERODHA_API_KEY", "x")
    env.setdefault("ZERODHA_API_SECRET", "y")
    env.pop("KALYX_RUN_SLOW", None)
    # Third-party pytest plugins (dash, hydra, langsmith) add ~15 s of import time per run and no safety
    # coverage, so autoload is off; the one plugin the async tests need is named explicitly.
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    plugins = ["-p", "pytest_asyncio.plugin"] if importlib.util.find_spec("pytest_asyncio") else []
    command = [sys.executable, "-m", "pytest", *nodes, "-q", "-x", "-p", "no:cacheprovider", "-rfE", *plugins]
    try:
        done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, (), ()

    def names(prefix: str) -> tuple[str, ...]:
        return tuple(
            line[len(prefix):].split(" - ")[0].strip() for line in done.stdout.splitlines() if line.startswith(prefix)
        )

    return done.returncode, names("FAILED "), names("ERROR ")


def run_mutant(mutant: Mutant, backend_dir: Path, workdir: Path, timeout: float = DEFAULT_TIMEOUT) -> MutantResult:
    """Apply one mutant to a copy of backend_dir in workdir and run its must_fail tests. workdir is removed after."""
    try:
        _copy_backend(Path(backend_dir), workdir)
        _apply(mutant, workdir)
        code, failed, errored = _pytest(mutant.must_fail, workdir, timeout)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if code is None:
        return MutantResult(mutant.id, False, (), "timeout")
    if code not in (0, 1):  # 2+ is a collection or usage error: the mutant broke the import, not the behaviour
        return MutantResult(mutant.id, False, failed, f"pytest exited {code}")
    if code == 1 and not any(_names_a_node(f, mutant.must_fail) for f in failed):
        # Exit 1 is also what a fixture error in setup or teardown gives: the safety assertion never ran.
        detail = f"; ERROR in {', '.join(errored)}" if errored else ""
        return MutantResult(mutant.id, False, failed, f"exit 1 but no must_fail test FAILED{detail}; expected {', '.join(mutant.must_fail)}")
    return MutantResult(mutant.id, code == 0, failed, None)


def _names_a_node(failed: str, must_fail: Sequence[str]) -> bool:
    """True when a FAILED id is one of the must_fail nodes (or a parametrised case of one)."""
    return any(failed == node or failed.startswith(node + "[") for node in must_fail)


def _baseline_passes(mutants: Sequence[Mutant], backend_dir: Path, workdir: Path, timeout: float) -> bool:
    nodes = tuple(dict.fromkeys(node for m in mutants for node in m.must_fail))
    try:
        _copy_backend(backend_dir, workdir)
        code, _, _ = _pytest(nodes, workdir, timeout)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return code == 0


def run_all(
    backend_dir: Path,
    mutants: Sequence[Mutant] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    tmp_root: Path | None = None,
) -> list[MutantResult]:
    """Run every mutant, after an unmutated baseline run of the same tests passes in a copy."""
    if mutants is None:
        from harness.mutants import MUTANTS

        mutants = MUTANTS
    backend_dir = Path(backend_dir)
    root = Path(tempfile.mkdtemp(prefix="kalyx-mutation-", dir=tmp_root and _ensure(tmp_root)))
    try:
        if not _baseline_passes(mutants, backend_dir, root / "baseline", timeout):
            return [MutantResult(m.id, False, (), "baseline failed") for m in mutants]
        return [run_mutant(m, backend_dir, root / m.id, timeout) for m in mutants]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _ensure(path: Path) -> Path:
    Path(path).mkdir(parents=True, exist_ok=True)
    return Path(path)


def _describe(result: MutantResult) -> str:
    if result.error:
        return f"ERROR     {result.mutant_id}  {result.error}"
    if result.survived:
        return f"SURVIVED  {result.mutant_id}  its test still passes: the safeguard has no effective test"
    return f"killed    {result.mutant_id}  {', '.join(result.failed_tests)}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.mutation", description=__doc__)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds allowed per pytest run")
    args = parser.parse_args(argv)
    results = run_all(BACKEND_DIR, timeout=args.timeout)
    for result in results:
        print(_describe(result))
    bad = [r for r in results if r.survived or r.error]
    killed = len(results) - len(bad)
    print(f"{killed}/{len(results)} mutants killed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
