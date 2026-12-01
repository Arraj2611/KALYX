"""Injectable time. Replayed code asks a Clock for the time; it never reads the wall."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable

Clock = Callable[[], datetime]  # always timezone-aware UTC


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


def _require_aware(moment: datetime) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("clock times must be timezone-aware")


class ControlledClock:
    """A clock that only moves when told to, and only forward."""

    def __init__(self, start: datetime) -> None:
        _require_aware(start)
        self._now = start.astimezone(timezone.utc)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("a clock cannot move backwards")
        self._now += delta

    def set(self, moment: datetime) -> None:
        _require_aware(moment)
        moment = moment.astimezone(timezone.utc)
        if moment < self._now:
            raise ValueError("a clock cannot move backwards")
        self._now = moment
