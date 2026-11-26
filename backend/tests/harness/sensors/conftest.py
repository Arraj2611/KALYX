"""Keeps every sensor test off the real data root (backend/data/).

An autouse fixture points ``nse_commands.default_paths`` at a fresh temporary directory, and wraps the two places
the commands touch a root or a database (``_run_lock`` and ``_open``) so that a path inside the real data root fails
the test before anything is created, locked, read or removed there. The guard records every attempt too, and the
fixture fails the test at teardown if one was made (in case a test swallowed the AssertionError).

The one test that checks the real default paths asks for the ``real_default_paths`` fixture: it computes paths only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.sensors import nse_commands

_REAL_DEFAULT_PATHS = nse_commands.default_paths
REAL_DATA_DIR = Path(nse_commands.__file__).resolve().parents[2] / "data"


def inside_real_data(path) -> bool:
    resolved = Path(path).resolve()
    return resolved == REAL_DATA_DIR or REAL_DATA_DIR in resolved.parents


class DataRootGuard:
    def __init__(self) -> None:
        self.reached: list[str] = []

    def check(self, *paths) -> None:
        for path in paths:
            if inside_real_data(path):
                self.reached.append(str(path))
                raise AssertionError(f"a sensor test reached the real data root: {path}")


@pytest.fixture(autouse=True)
def data_root_guard(monkeypatch, tmp_path_factory) -> DataRootGuard:
    redirected = tmp_path_factory.mktemp("default_data")
    monkeypatch.setattr(
        nse_commands, "default_paths", lambda: (redirected / "nse_archive", redirected / "harness_store.db")
    )
    guard = DataRootGuard()
    real_lock, real_open = nse_commands._run_lock, nse_commands._open

    def guarded_lock(root, clock):
        guard.check(root)
        return real_lock(root, clock)

    def guarded_open(root, db, *args, **kwargs):
        guard.check(root, db)
        return real_open(root, db, *args, **kwargs)

    monkeypatch.setattr(nse_commands, "_run_lock", guarded_lock)
    monkeypatch.setattr(nse_commands, "_open", guarded_open)
    yield guard
    assert guard.reached == [], f"a sensor test reached the real data root: {guard.reached}"


@pytest.fixture
def real_default_paths():
    """The unpatched ``default_paths``: it only computes paths and creates nothing."""
    return _REAL_DEFAULT_PATHS
