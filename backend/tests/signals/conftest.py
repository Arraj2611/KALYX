"""No signals test may touch the real data folder: a stray kill flag there blocks every real signal."""

from pathlib import Path

import pytest

from app.signals import __main__ as command

# the package's own paths, read before any test repoints them
REAL_PATHS = {name: getattr(command, name) for name in ("DATA_DIR", "STORE_PATH", "KILL_FLAG_PATH", "LOCK_PATH")}


@pytest.fixture(autouse=True)
def signals_data_in_tmp(tmp_path_factory, monkeypatch) -> Path:
    """Point every package data path at a throwaway folder. A test may repoint them at its own."""
    folder = tmp_path_factory.mktemp("signals-data")
    monkeypatch.setattr(command, "DATA_DIR", folder)
    monkeypatch.setattr(command, "STORE_PATH", folder / "signals.db")
    monkeypatch.setattr(command, "KILL_FLAG_PATH", folder / "kill.flag")
    monkeypatch.setattr(command, "LOCK_PATH", folder / "run.lock")
    return folder


@pytest.fixture
def real_paths() -> dict[str, Path]:
    return dict(REAL_PATHS)
