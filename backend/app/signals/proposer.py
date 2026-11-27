"""The entry rule, a breakout of the opening range, and the random-side baseline it is measured against.

Both are pure: the candles, the time and what was already proposed go in. The rule is a starting point to be
measured, not a claim of edge.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal, Optional, Sequence, Union
from zoneinfo import ZoneInfo

from app.signals.models import Candle
from app.signals.settings import SignalSettings

_IST = ZoneInfo("Asia/Kolkata")
_BAR = timedelta(minutes=5)
_OPEN = time(9, 15)
_STALE_AFTER = timedelta(minutes=10)  # since the latest completed candle ended

Direction = Literal["UP", "DOWN"]


@dataclass(frozen=True)
class Proposal:
    """A side to look at. The index reaching ``invalidation`` proves it wrong."""

    direction: Direction
    invalidation: float
    reason: str
    candle_start: datetime  # of the candle that broke out; aware UTC


def propose(
    candles: Sequence[Candle], now: datetime, proposed_today: set[str], settings: SignalSettings
) -> Union[Proposal, str]:
    """The proposal at ``now``, or the reason there is none.

    Only the first 5-minute close of the day beyond a side of the opening range, and beyond the average, can be
    proposed, and only while it is the latest completed candle and the candles are not stale. ``candles`` are
    5-minute candles in any order and may reach back over earlier sessions; of two with one start, the later in the
    sequence is used.
    """
    local = now.astimezone(_IST)
    if not settings.entry_from <= local.time() <= settings.entry_until:
        return "outside_entry_hours"

    by_start = {candle.start: candle for candle in candles}
    completed = [by_start[start] for start in sorted(by_start) if start + _BAR <= now]

    opening = _opening_range(completed, local.date(), settings.range_end)
    if opening is None:
        return "range_not_complete"
    if len(completed) < settings.sma_bars:
        return "too_few_candles"

    breakouts = _first_breakouts(completed, local.date(), opening, settings)  # earliest first
    latest = completed[-1]
    fresh = now - (latest.start + _BAR) <= _STALE_AFTER

    reason = "no_breakout"
    for breakout in breakouts:
        if breakout.direction in proposed_today:
            reason = "already_proposed"
        elif breakout.candle_start != latest.start or not fresh:
            reason = "missed_breakout"
        else:
            return breakout
    return reason  # with both sides unusable, that of the later breakout


def baseline(proposal: Proposal, index_price: float, day: date, seed: int) -> Proposal:
    """The proposal's pair: a side picked at random, wrong the same number of index points away from
    ``index_price``. The side depends only on ``day``, the proposal's direction and ``seed``, in any process."""
    key = f"{seed}|{day.isoformat()}|{proposal.direction}"
    direction: Direction = "UP" if hashlib.sha256(key.encode("utf-8")).digest()[0] % 2 == 0 else "DOWN"
    distance = abs(index_price - proposal.invalidation)
    return Proposal(
        direction=direction,
        invalidation=index_price - distance if direction == "UP" else index_price + distance,
        reason=f"baseline: random side, wrong {distance:.2f} points from the index at {index_price:.2f}",
        candle_start=proposal.candle_start,
    )


def _opening_range(completed: list[Candle], today: date, range_end: time) -> Optional[tuple[float, float]]:
    """High and low from 09:15 to ``range_end``; ``None`` unless every candle of it is there."""
    by_start = {candle.start: candle for candle in completed}
    start = datetime.combine(today, _OPEN, tzinfo=_IST)
    end = datetime.combine(today, range_end, tzinfo=_IST)
    opening = []
    while start + _BAR <= end:
        if start not in by_start:
            return None
        opening.append(by_start[start])
        start += _BAR
    if not opening:
        return None
    return max(candle.high for candle in opening), min(candle.low for candle in opening)


def _first_breakouts(
    completed: list[Candle], today: date, opening: tuple[float, float], settings: SignalSettings
) -> list[Proposal]:
    """Today's first breakout of each side that has one, earliest first. ``completed`` is oldest first.

    A candle with fewer than ``sma_bars`` closes up to and including its own has no average and cannot break out.
    """
    high, low = opening
    range_end = datetime.combine(today, settings.range_end, tzinfo=_IST)
    found: dict[str, Proposal] = {}
    for position in range(settings.sma_bars - 1, len(completed)):
        candle = completed[position]
        if candle.start < range_end:  # which also leaves out every earlier session
            continue
        window = completed[position + 1 - settings.sma_bars : position + 1]
        average = sum(bar.close for bar in window) / settings.sma_bars
        if candle.close > high and candle.close > average:
            direction, side, edge, invalidation = "UP", "above", high, low
        elif candle.close < low and candle.close < average:
            direction, side, edge, invalidation = "DOWN", "below", low, high
        else:
            continue
        if direction not in found:
            reason = (
                f"first 5-minute close {side} the opening range: {candle.close:.2f} {side} {edge:.2f} and "
                f"{side} the {settings.sma_bars}-bar average {average:.2f}"
            )
            found[direction] = Proposal(direction, invalidation, reason, candle.start)
    return list(found.values())
