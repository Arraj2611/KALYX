"""Settings of the NIFTY signal wing, read from one YAML file and stamped with a version.

Nothing is defaulted: a missing, unknown or out-of-range setting is refused, so the version on a decision record
stands for exactly the values that produced it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

_HH_MM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


@dataclass(frozen=True)
class SignalSettings:
    """Times are India time. ``stop_pct`` is a fraction (0.35); ``max_spread_pct`` is in percent (5.0)."""

    cycle_seconds: int
    strikes_each_side: int
    stale_seconds: int
    candle_settle_seconds: int
    per_second: int
    per_minute: int
    range_end: time
    sma_bars: int
    entry_from: time
    entry_until: time
    valid_seconds: int
    stop_pct: float
    target_r: float
    delta_low: float
    delta_high: float
    target_delta: float
    max_spread_pct: float
    min_open_interest: float
    min_volume: float
    min_days_to_expiry: float
    max_signals_per_day: int
    max_premium: Optional[float]  # None: no limit set
    daily_loss_stop: Optional[float]  # None: no limit set
    watch_seconds: int
    data_lost_seconds: int
    warn_at: time
    exit_at: time
    close_at: time
    heartbeat_minutes: int
    baseline_seed: int
    version: str


def _require(ok: bool, key: str, expected: str) -> None:
    if not ok:
        raise ValueError(f"setting '{key}' must be {expected}")


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return _is_whole(value) or (isinstance(value, float) and math.isfinite(value))


def _seed(key: str, value: Any) -> int:
    _require(_is_whole(value), key, "a whole number")
    return value


def _count(key: str, value: Any) -> int:
    _require(_is_whole(value) and value >= 1, key, "a whole number, 1 or more")
    return value


def _positive(key: str, value: Any) -> float:
    _require(_is_number(value) and value > 0, key, "a number above 0")
    return float(value)


def _not_negative(key: str, value: Any) -> float:
    _require(_is_number(value) and value >= 0, key, "a number, 0 or more")
    return float(value)


def _fraction(key: str, value: Any) -> float:
    _require(_is_number(value) and 0 < value < 1, key, "a number above 0 and below 1")
    return float(value)


def _optional_amount(key: str, value: Any) -> Optional[float]:
    return None if value is None else _positive(key, value)


def _clock_time(key: str, value: Any) -> time:
    _require(isinstance(value, str) and _HH_MM.fullmatch(value) is not None, key, 'a quoted time, "HH:MM"')
    return time.fromisoformat(value)


_PARSERS: dict[str, Callable[[str, Any], Any]] = {
    "cycle_seconds": _count,
    "strikes_each_side": _count,
    "stale_seconds": _count,
    "candle_settle_seconds": _count,
    "per_second": _count,
    "per_minute": _count,
    "range_end": _clock_time,
    "sma_bars": _count,
    "entry_from": _clock_time,
    "entry_until": _clock_time,
    "valid_seconds": _count,
    "stop_pct": _fraction,
    "target_r": _positive,
    "delta_low": _fraction,
    "delta_high": _fraction,
    "target_delta": _fraction,
    "max_spread_pct": _positive,
    "min_open_interest": _not_negative,
    "min_volume": _not_negative,
    "min_days_to_expiry": _not_negative,
    "max_signals_per_day": _count,
    "max_premium": _optional_amount,
    "daily_loss_stop": _optional_amount,
    "watch_seconds": _count,
    "data_lost_seconds": _count,
    "warn_at": _clock_time,
    "exit_at": _clock_time,
    "close_at": _clock_time,
    "heartbeat_minutes": _count,
    "baseline_seed": _seed,
}


def _check_order(v: dict[str, Any]) -> None:
    """Settings that are each valid but contradict one another."""
    _require(v["delta_low"] <= v["target_delta"] <= v["delta_high"], "target_delta", "from delta_low to delta_high")
    _require(v["entry_from"] < v["entry_until"], "entry_until", "later than entry_from")
    _require(v["entry_until"] <= v["exit_at"], "exit_at", "no earlier than entry_until")
    _require(v["warn_at"] <= v["exit_at"], "warn_at", "no later than exit_at")
    _require(v["exit_at"] <= v["close_at"], "close_at", "no earlier than exit_at")


def _version(values: dict[str, Any]) -> str:
    """From the parsed values, so comments, key order and ``2`` for ``2.0`` do not count as a change."""
    text = json.dumps(values, sort_keys=True, default=lambda moment: moment.strftime("%H:%M"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def load_settings(path: Path) -> SignalSettings:
    """The settings in ``path``. Raises ``ValueError``, naming the setting, for anything it cannot accept."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected one 'name: value' line per setting")
    unknown = sorted(str(key) for key in raw.keys() - _PARSERS.keys())
    if unknown:
        raise ValueError(f"{path}: unknown setting(s): {', '.join(unknown)}")
    missing = sorted(_PARSERS.keys() - raw.keys())
    if missing:
        raise ValueError(f"{path}: missing setting(s): {', '.join(missing)}")
    values = {key: parse(key, raw[key]) for key, parse in _PARSERS.items()}
    _check_order(values)
    return SignalSettings(**values, version=_version(values))
