"""The settings file holds broker keys: it must load them, and never show a value in an error or a repr."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

BACKEND = Path(__file__).resolve().parents[1]
REQUIRED = "ZERODHA_API_KEY=dummy-zk\nZERODHA_API_SECRET=dummy-zs\n"


def _env(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(REQUIRED + extra, encoding="utf-8")
    return path


def test_settings_built_during_tests_do_not_read_the_env_file_in_the_working_directory(tmp_path: Path, monkeypatch):
    _env(tmp_path, "GROWW_API_KEY=from-the-working-directory\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROWW_API_KEY", raising=False)

    assert Settings().GROWW_API_KEY is None
    # fixed when app.config was first imported, so this also covers the app-wide `settings` object
    assert Settings.model_config["env_file"] == os.devnull


def test_the_app_still_reads_the_env_file_in_the_working_directory(tmp_path: Path):
    _env(tmp_path, "GROWW_API_KEY=dummy-token\n")
    own = ("KALYX_ENV_FILE", "ZERODHA_API_KEY", "ZERODHA_API_SECRET", "GROWW_API_KEY", "GROWW_TOTP_SECRET")
    env = {name: value for name, value in os.environ.items() if name.upper() not in own}
    env["PYTHONPATH"] = str(BACKEND)
    code = "from app.config import settings as s; print(s.ZERODHA_API_KEY, s.GROWW_API_KEY.get_secret_value())"

    run = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True)

    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["dummy-zk", "dummy-token"]


def test_groww_keys_in_the_env_file_load_and_stay_masked(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GROWW_API_KEY", raising=False)
    monkeypatch.delenv("GROWW_TOTP_SECRET", raising=False)

    loaded = Settings(_env_file=_env(tmp_path, "GROWW_API_KEY=dummy-token\nGROWW_TOTP_SECRET=DUMMYSECRET\n"))

    assert loaded.GROWW_API_KEY.get_secret_value() == "dummy-token"
    assert loaded.GROWW_TOTP_SECRET.get_secret_value() == "DUMMYSECRET"
    shown = repr(loaded) + str(loaded.model_dump())
    assert "dummy-token" not in shown and "DUMMYSECRET" not in shown


def test_the_groww_keys_are_optional(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GROWW_API_KEY", raising=False)
    monkeypatch.delenv("GROWW_TOTP_SECRET", raising=False)

    loaded = Settings(_env_file=_env(tmp_path, ""))

    assert loaded.GROWW_API_KEY is None and loaded.GROWW_TOTP_SECRET is None


def test_a_rejected_setting_never_prints_its_value(tmp_path: Path):
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=_env(tmp_path, "SOME_MISTYPED_KEY=very-private-value\n"))

    assert "SOME_MISTYPED_KEY" in str(caught.value)
    assert "very-private-value" not in str(caught.value)
