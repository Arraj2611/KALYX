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

from app.signals.models import CANDLE_LENGTH, SESSION_OPEN, Candle, completed_candles, regular_session
from app.signals.settings import SignalSettings

_IST = ZoneInfo("Asia/Kolkata")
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
    sequence is used. Only completed ones of the regular session are judged or averaged.
    """
    local = now.astimezone(_IST)
    if not settings.entry_from <= local.time() <= settings.entry_until:
        return "outside_entry_hours"

    by_start = {candle.start: candle for candle in regular_session(candles)}
    in_order = [by_start[start] for start in sorted(by_start)]
    completed = completed_candles(in_order, now, settings.candle_settle_seconds)

    opening = _opening_range(completed, local.date(), settings.range_end)
    if opening is None:
        return "range_not_complete"
    range_end = datetime.combine(local.date(), settings.range_end, tzinfo=_IST)
    # With these, every candle after the range has an average, so none of them can be passed over unjudged.
    if sum(candle.start < range_end for candle in completed) < settings.sma_bars - 1:
        return "too_few_candles"

    breakouts = _first_breakouts(completed, range_end, opening, settings.sma_bars)  # earliest first
    latest = completed[-1]
    fresh = now - (latest.start + CANDLE_LENGTH) <= _STALE_AFTER

    reason = "no_breakout"
    for breakout in breakouts:
        if breakout.direction in proposed_today:
            reason = "already_proposed"
        elif breakout.candle_start != latest.start or not fresh:
            reason = "missed_breakout"
        else:
            return breakout
    return reason  # with both sides unusable, that of the later breakout


def candles_stale(candles: Sequence[Candle], now: datetime, settings: SignalSettings) -> bool:
    """Whether, at ``now`` in a session, the candle feed has stopped: more than 10 minutes since the latest
    completed candle of the regular session ended, counted from today's open at the earliest."""
    opened = datetime.combine(now.astimezone(_IST).date(), SESSION_OPEN, tzinfo=_IST)
    completed = completed_candles(regular_session(candles), now, settings.candle_settle_seconds)
    latest_end = max([opened, *(candle.start + CANDLE_LENGTH for candle in completed)])
    return now - latest_end > _STALE_AFTER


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
    start = datetime.combine(today, SESSION_OPEN, tzinfo=_IST)
    end = datetime.combine(today, range_end, tzinfo=_IST)
    opening = []
    while start + CANDLE_LENGTH <= end:
        if start not in by_start:
            return None
        opening.append(by_start[start])
        start += CANDLE_LENGTH
    if not opening:
        return None
    return max(candle.high for candle in opening), min(candle.low for candle in opening)


def _first_breakouts(
    completed: list[Candle], range_end: datetime, opening: tuple[float, float], sma_bars: int
) -> list[Proposal]:
    """Today's first breakout of each side that has one, earliest first. ``completed`` is oldest first and has at
    least ``sma_bars - 1`` candles starting before ``range_end``."""
    high, low = opening
    found: dict[str, Proposal] = {}
    for position, candle in enumerate(completed):
        if candle.start < range_end:  # which also leaves out every earlier session
            continue
        window = completed[position + 1 - sma_bars : position + 1]
        average = sum(bar.close for bar in window) / sma_bars
        if candle.close > high and candle.close > average:
            direction, side, edge, invalidation = "UP", "above", high, low
        elif candle.close < low and candle.close < average:
            direction, side, edge, invalidation = "DOWN", "below", low, high
        else:
            continue
        if direction not in found:
            reason = (
                f"first 5-minute close {side} the opening range: {candle.close:.2f} {side} {edge:.2f} and "
                f"{side} the {sma_bars}-bar average {average:.2f}"
            )
            found[direction] = Proposal(direction, invalidation, reason, candle.start)
    return list(found.values())
