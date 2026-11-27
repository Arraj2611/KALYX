"""The settings file holds broker keys: it must load them, and never show a value in an error or a repr."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

REQUIRED = "ZERODHA_API_KEY=dummy-zk\nZERODHA_API_SECRET=dummy-zs\n"


def _env(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(REQUIRED + extra, encoding="utf-8")
    return path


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
