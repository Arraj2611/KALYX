"""The day's report: what was decided, what the signals did, and whether the rule beats its baseline.

Read-only over the store. It states what was seen: a run of a few minutes shows its first and last decision, not a
normal-looking empty day, and a signal still open is listed but not scored.
"""

from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from app.signals.costs import Costs
from app.signals.scoring import NEEDED, evidence, left_out, net_rupees, outcome, pairs
from app.signals.store import Signal, SignalStore

_IST = ZoneInfo("Asia/Kolkata")
_UNSCORED_WARNING = 0.10
_ENDING = "Quotes are sampled, so moves between samples are missed. Not financial advice."


def report_lines(store: SignalStore, day: date, costs: Optional[Costs], settings_version: str) -> list[str]:
    today = store.signals_on(day)
    published = [s for s in today if s.kind == "published"]
    blocked = [s for s in today if s.kind == "blocked"]
    twins = {s.paired_with: s for s in today if s.kind == "baseline"}
    basis = "NET after charges" if costs is not None else "GROSS, charges not set"

    lines = [f"Signal report {day} ({basis})"]
    lines += _decisions(store, day)
    lines.append(f"Published signals: {len(published)}")
    lines += [_signal_line(s, twins.get(s.signal_id), costs) for s in published]
    lines += _day_lines(published, twins, costs)
    lines.append(f"Blocked signals (not traded, what would have happened): {len(blocked)}")
    lines += [f"  {s.signal_id}  {s.side} {s.symbol}  {_result(s, costs)}" for s in blocked]
    lines += _owner(store, published, costs)
    lines.append(_unscored(published))
    lines += _evidence(store, costs, settings_version)
    lines.append(_ENDING)
    return lines


def save_report(folder: Path, day: date, lines: Sequence[str]) -> Path:
    """``<folder>/YYYY-MM-DD.txt``, replacing an earlier report of the day."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day:%Y-%m-%d}.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _money(value: float) -> str:
    return f"{value:+.2f}"


def _clock(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return f"{moment.astimezone(_IST):%H:%M}"


def _decisions(store: SignalStore, day: date) -> list[str]:
    made = store.decisions(day)
    if not made:
        return ["Decisions: 0"]
    counts = Counter(d.status for d in made)
    head = ", ".join(f"{name} {counts[name]}" for name in ("published", "blocked", "no_trade"))
    ordered = sorted(made, key=lambda d: d.at if d.at.tzinfo else d.at.replace(tzinfo=timezone.utc))
    lines = [f"Decisions: {len(made)} ({head}), first {_clock(ordered[0].at)}, last {_clock(ordered[-1].at)}"]
    reasons = Counter(d.reason.split(";")[0].strip() for d in made if d.status == "no_trade")
    lines += [f"  no_trade  {reason}  x{count}" for reason, count in reasons.most_common()]
    return lines


def _result(signal: Signal, costs: Optional[Costs]) -> str:
    if signal.state == "exited":
        net = outcome(signal, costs)
        return (f"bought {signal.fill_price:.2f}, sold {signal.exit_price:.2f} ({signal.exit_reason})  "
                f"{_money(net)}") if net is not None else "not scored"
    return {
        "expired": "not filled",
        "unscored": "unscored (data gap)",
    }.get(signal.state, "still open")


def _signal_line(signal: Signal, twin: Optional[Signal], costs: Optional[Costs]) -> str:
    mode = "dry run" if signal.dry_run else "hand trading"
    line = f"  {signal.signal_id} ({mode})  {signal.side} {signal.symbol}  {_result(signal, costs)}"
    if signal.state not in ("exited", "expired"):
        return line
    against = None if twin is None else outcome(twin, costs)
    return f"{line}  | baseline {'none' if against is None else _money(against)}"


def _day_lines(published: Sequence[Signal], twins: dict, costs: Optional[Costs]) -> list[str]:
    """The day's totals. A dry run and a hand-trading run of one day follow the same market, so their money is not
    added together."""
    modes = sorted({s.dry_run for s in published}, reverse=True)
    if len(modes) < 2:
        return [_day_line("Day", published, twins, costs)]
    return [
        _day_line(f"Day ({'dry run' if dry else 'hand trading'})", [s for s in published if s.dry_run == dry],
                  twins, costs)
        for dry in modes
    ]


def _day_line(label: str, published: Sequence[Signal], twins: dict, costs: Optional[Costs]) -> str:
    """The rule's total is all it made; the baseline's covers those of them that have a score. Whatever makes the
    two differ, or is missing from both, is said on the line."""
    rule = baseline = 0.0
    unscored = unmatched = 0
    for signal in published:
        scored = outcome(signal, costs)
        if scored is None:
            unscored += 1
            continue
        rule += scored
        twin = twins.get(signal.signal_id)
        against = None if twin is None else outcome(twin, costs)
        if against is None:
            unmatched += 1
        else:
            baseline += against
    line = f"{label}: rule {_money(rule)}, baseline {_money(baseline)}"
    if unmatched:
        line += f" - not like for like: {unmatched} with no baseline score"
    if unscored:
        line += f" - left out: {unscored} open or unscored"
    return line


def _owner(store: SignalStore, published: Sequence[Signal], costs: Optional[Costs]) -> list[str]:
    lines = []
    for signal in published:
        said = {r.action: r for r in store.reports(signal.signal_id)}
        took, closed = said.get("took"), said.get("closed")
        if took is None or took.price is None:
            continue
        if closed is None or closed.price is None:
            lines.append(f"  {signal.signal_id}  took {took.price:.2f}, not closed yet")
        else:
            net = net_rupees(took.price, closed.price, signal.quantity, costs)
            lines.append(f"  {signal.signal_id}  took {took.price:.2f}, closed {closed.price:.2f}  {_money(net)}")
    return ["Your reported trades: none"] if not lines else [f"Your reported trades: {len(lines)}", *lines]


def _unscored(published: Sequence[Signal]) -> str:
    unscored = sum(1 for s in published if s.state == "unscored")
    total = unscored + sum(1 for s in published if s.state == "exited")
    line = f"Unscored: {unscored} of {total}"
    return f"{line} - WARNING above 10%" if total and unscored / total > _UNSCORED_WARNING else line


def _evidence(store: SignalStore, costs: Optional[Costs], settings_version: str) -> list[str]:
    signals = store.every_signal()
    found = evidence(pairs(signals, costs, settings_version), costs)
    head = f"Evidence (settings {settings_version}): "
    if found.count < NEEDED:
        head += f"{found.count} of {NEEDED} closed pairs"
    else:
        head += f"{found.count} closed pairs"
    if found.mean is not None:
        head += f", mean difference {_money(found.mean)}"
    lines = [f"{head}: {found.verdict}"]
    if found.low is not None and found.high is not None:
        lines.append(f"  95% interval {_money(found.low)} to {_money(found.high)}")
    lost = left_out(signals, settings_version)
    if lost:
        total = found.count + lost
        line = f"  Left out for missing data: {lost} of {total} (unscored, or no scored baseline)"
        lines.append(f"{line} - WARNING above 10%" if lost / total > _UNSCORED_WARNING else line)
    return lines
