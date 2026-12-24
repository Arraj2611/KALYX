"""Scoring signals in rupees and deciding what the scores prove. Pure: no files, no clock.

The evidence is the mean of (rule net - baseline net) over published signals that closed, one per India day and
direction, of the current settings version. A baseline that never filled scores 0; one that went unscored or is still
open drops the pair, so it cannot be counted either way. Until ``NEEDED`` pairs the count is shown and nothing is
claimed. From ``NEEDED`` the mean gets a 95% interval from resampling whole days, since the pairs of one day are not
independent. Without charges nothing can beat the baseline, only the gross figure is shown.
"""

import random
from dataclasses import dataclass
from datetime import date
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from app.signals.costs import Costs, round_trip
from app.signals.store import Signal

NEEDED = 200
_IST = ZoneInfo("Asia/Kolkata")
_PERCENT_LOW, _PERCENT_HIGH = 2.5, 97.5


@dataclass(frozen=True)
class Pair:
    signal_id: str  # the rule's signal
    day: date  # India day
    rule: float  # rupees, net of charges when they are set
    baseline: float


@dataclass(frozen=True)
class Evidence:
    count: int
    mean: Optional[float]  # None only when there are no pairs
    low: Optional[float]  # None below NEEDED
    high: Optional[float]
    verdict: str  # "UNPROVEN" or "BEATS BASELINE"


def net_rupees(fill: float, exit: float, quantity: int, costs: Optional[Costs]) -> float:
    gross = (exit - fill) * quantity
    return gross if costs is None else gross - round_trip(costs, fill, exit, quantity)


def outcome(signal: Signal, costs: Optional[Costs]) -> Optional[float]:
    """What a closed signal made. Never filled means nothing was bought: 0. Open, or not scored: ``None``."""
    if signal.state == "expired":
        return 0.0
    if signal.state == "exited" and signal.fill_price is not None and signal.exit_price is not None:
        return net_rupees(signal.fill_price, signal.exit_price, signal.quantity, costs)
    return None


def pairs(signals: Sequence[Signal], costs: Optional[Costs], settings_version: str) -> list[Pair]:
    """The rule's published signal of each India day and direction, the earliest if a dry run and a hand-trading
    run both made one, against the baseline made with it. It is that earliest signal or none: another that closed
    does not stand in for one that did not, so the pairs do not lean on which signal happened to finish."""
    baselines = _baselines(signals)
    found = []
    for (day, _direction), signal in _chosen(signals, settings_version).items():
        rule = outcome(signal, costs) if signal.state == "exited" else None
        twin = baselines.get(signal.signal_id)
        against = None if twin is None else outcome(twin, costs)
        if rule is not None and against is not None:
            found.append(Pair(signal.signal_id, day, rule, against))
    return sorted(found, key=lambda p: (p.day, p.signal_id))


def left_out(signals: Sequence[Signal], settings_version: str) -> int:
    """The pairs lost to missing data: the rule's signal went unscored, or it closed and its baseline is missing or
    went unscored. Unfilled and still open signals are not counted. Gaps need not fall evenly on winners and losers,
    so the reader is told how many there are."""
    baselines = _baselines(signals)
    lost = 0
    for signal in _chosen(signals, settings_version).values():
        twin = baselines.get(signal.signal_id)
        if signal.state == "unscored" or (signal.state == "exited" and (twin is None or twin.state == "unscored")):
            lost += 1
    return lost


def _baselines(signals: Sequence[Signal]) -> dict[str, Signal]:
    return {s.paired_with: s for s in signals if s.kind == "baseline"}


def _chosen(signals: Sequence[Signal], settings_version: str) -> dict[tuple[date, str], Signal]:
    """The earliest published signal of each India day and direction, of this settings version."""
    published = sorted(
        (s for s in signals if s.kind == "published" and s.settings_version == settings_version),
        key=lambda s: (s.created_at, s.signal_id),
    )
    chosen: dict[tuple[date, str], Signal] = {}
    for signal in published:
        chosen.setdefault((signal.created_at.astimezone(_IST).date(), signal.direction), signal)
    return chosen


def interval(found: Sequence[Pair], *, resamples: int = 10_000, seed: int = 20261216) -> tuple[float, float]:
    """The 2.5th and 97.5th percentile of the mean difference over ``resamples`` draws of whole days, with
    replacement, as many days as there are."""
    if not found:
        raise ValueError("no pairs to resample")
    by_day: dict[date, list[float]] = {}
    for pair in found:
        by_day.setdefault(pair.day, []).append(pair.rule - pair.baseline)
    sums = [sum(values) for values in by_day.values()]
    sizes = [len(values) for values in by_day.values()]
    draw = random.Random(seed)
    means = []
    for _ in range(resamples):
        picked = [draw.randrange(len(sums)) for _ in sums]
        means.append(sum(sums[i] for i in picked) / sum(sizes[i] for i in picked))
    means.sort()
    return means[_index(_PERCENT_LOW, resamples)], means[_index(_PERCENT_HIGH, resamples)]


def _index(percent: float, size: int) -> int:
    return min(size - 1, max(0, int(percent / 100 * size)))


def evidence(found: Sequence[Pair], costs: Optional[Costs]) -> Evidence:
    count = len(found)
    if count == 0:
        return Evidence(0, None, None, None, "UNPROVEN")
    mean = sum(p.rule - p.baseline for p in found) / count
    if count < NEEDED:
        return Evidence(count, mean, None, None, "UNPROVEN")
    low, high = interval(found)
    beats = costs is not None and low > 0
    return Evidence(count, mean, low, high, "BEATS BASELINE" if beats else "UNPROVEN")
