"""The signal wing's settings: the shipped values, the version stamp, and refusal of anything unexpected."""

from dataclasses import FrozenInstanceError, asdict
from datetime import time
from pathlib import Path

import pytest
import yaml

from app.signals.settings import load_settings

SHIPPED = Path(__file__).resolve().parents[2] / "config" / "signals.yaml"


def _copy(tmp_path: Path, changes: dict, drop: tuple = (), name: str = "signals.yaml") -> Path:
    values = yaml.safe_load(SHIPPED.read_text(encoding="utf-8"))
    values.update(changes)
    for key in drop:
        del values[key]
    path = tmp_path / name
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    return path


def test_shipped_settings_carry_the_spec_values():
    s = load_settings(SHIPPED)
    assert (s.stop_pct, s.target_r, s.valid_seconds, s.max_signals_per_day) == (0.35, 2.0, 180, 3)
    assert (s.entry_from, s.entry_until, s.exit_at) == (time(9, 30), time(14, 45), time(15, 10))
    assert s.max_premium is None and s.daily_loss_stop is None and s.min_days_to_expiry == 1.0


def test_every_shipped_value_is_the_agreed_one():
    values = asdict(load_settings(SHIPPED))
    del values["version"]
    assert values == {
        "cycle_seconds": 60,
        "strikes_each_side": 8,
        "stale_seconds": 120,
        "candle_settle_seconds": 60,
        "per_second": 8,
        "per_minute": 240,
        "range_end": time(9, 30),
        "sma_bars": 20,
        "entry_from": time(9, 30),
        "entry_until": time(14, 45),
        "valid_seconds": 180,
        "stop_pct": 0.35,
        "target_r": 2.0,
        "delta_low": 0.30,
        "delta_high": 0.55,
        "target_delta": 0.40,
        "max_spread_pct": 5.0,
        "min_open_interest": 1000,
        "min_volume": 100,
        "min_days_to_expiry": 1.0,
        "max_signals_per_day": 3,
        "max_premium": None,
        "daily_loss_stop": None,
        "watch_seconds": 3,
        "data_lost_seconds": 30,
        "warn_at": time(15, 0),
        "exit_at": time(15, 10),
        "close_at": time(15, 30),
        "heartbeat_minutes": 15,
        "baseline_seed": 20261127,
    }


def test_loaded_settings_cannot_be_changed():
    s = load_settings(SHIPPED)
    with pytest.raises(FrozenInstanceError):
        s.stop_pct = 0.5


def test_version_changes_with_content(tmp_path: Path):
    shipped = load_settings(SHIPPED).version
    same = load_settings(_copy(tmp_path, {}, name="same.yaml")).version  # reordered, comments gone
    changed = load_settings(_copy(tmp_path, {"target_r": 3.0}, name="changed.yaml")).version

    assert len(shipped) == 12 and set(shipped) <= set("0123456789abcdef")
    assert same == shipped
    assert changed != shipped


def test_the_same_number_written_another_way_keeps_the_version(tmp_path: Path):
    assert load_settings(_copy(tmp_path, {"target_r": 2})).version == load_settings(SHIPPED).version


def test_the_loss_limits_can_be_set(tmp_path: Path):
    s = load_settings(_copy(tmp_path, {"max_premium": 12000, "daily_loss_stop": 5000.5}))
    assert (s.max_premium, s.daily_loss_stop) == (12000.0, 5000.5)


@pytest.mark.parametrize("bad", [
    {"stop_pct": 0}, {"stop_pct": 1}, {"target_r": 0}, {"max_signals_per_day": 0}, {"unknown_key": 1},
    {"version": "abc"},
    {"cycle_seconds": 0}, {"cycle_seconds": 1.5},
    {"candle_settle_seconds": 0}, {"candle_settle_seconds": -60}, {"candle_settle_seconds": 60.0},
    {"per_second": True}, {"sma_bars": "20"},
    {"baseline_seed": None}, {"target_r": float("inf")}, {"stop_pct": float("nan")}, {"stop_pct": None},
    {"max_spread_pct": 0}, {"min_volume": -1}, {"max_premium": 0}, {"daily_loss_stop": -100},
    {"delta_high": 1.0}, {"target_delta": 0.60}, {"delta_low": 0.45},
    {"entry_from": "9:30"}, {"close_at": "25:00"}, {"range_end": 930},
    {"entry_until": "09:00"}, {"exit_at": "15:40"}, {"warn_at": "15:20"},
])
def test_bad_or_unknown_setting_is_refused(tmp_path: Path, bad: dict):
    with pytest.raises(ValueError, match=next(iter(bad))):
        load_settings(_copy(tmp_path, bad))


def test_a_missing_setting_is_refused_by_name(tmp_path: Path):
    with pytest.raises(ValueError, match="stop_pct"):
        load_settings(_copy(tmp_path, {}, drop=("stop_pct",)))


def test_an_unquoted_time_is_refused(tmp_path: Path):
    # YAML reads a bare 14:45 as the number 885
    text = SHIPPED.read_text(encoding="utf-8").replace('entry_until: "14:45"', "entry_until: 14:45")
    path = tmp_path / "signals.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="entry_until"):
        load_settings(path)


@pytest.mark.parametrize("text", ["", "- 1\n- 2\n"])
def test_a_file_that_is_not_a_list_of_settings_is_refused(tmp_path: Path, text: str):
    path = tmp_path / "signals.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="signals.yaml"):
        load_settings(path)
