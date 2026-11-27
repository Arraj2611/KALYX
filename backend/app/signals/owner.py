"""What the owner tells the wing and asks it: reports of their own trades, and the status of the day.

A report decides what blocks the next signal and which alerts go on, so a doubtful one is refused and nothing is
changed. It is taken on the day of its signal, except the close of a position still open, which may come later.
A report is only recorded here. The watcher of a running ``run`` reads it and sends what follows from it;
what is said here is what to expect, and plainly when nothing is watching.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from app.signals.cycle import kill_is_on
from app.signals.lock import DRY_RUN_RUN, HAND_TRADING_RUN, RECORD, Holder
from app.signals.notify import DRY_RUN, india_time
from app.signals.settings import SignalSettings
from app.signals.store import Signal, SignalStore

_IST = ZoneInfo("Asia/Kolkata")
_STOP_COMMAND = "python -m app.signals stop"
# A reported price is held to these multiples of the signal's limit, so that a mistyped one (14055 for 140.55) is
# not recorded: the owner's stop and target, and the day's loss, are worked out from it.
_TOOK_FROM, _TOOK_TO = Decimal("0.5"), Decimal("1.5")
_CLOSED_TO = Decimal("10")  # and above 0
_PAISA = Decimal("0.01")
# As in the alerts: an order is asked for only if the option is still held. A stop order left waiting after it is gone
# sells what is not held, which opens a short position.
_IF_HELD = "still hold it (check that your stop order has not filled)"
_ON_CLOSING = ("When you close it, cancel your stop order, check it shows cancelled (if it shows filled, do NOT "
               "sell), then sell.")
_NAMES = {RECORD: "record", DRY_RUN_RUN: "dry run", HAND_TRADING_RUN: "hand-trading run"}


class Refused(ValueError):
    """Why a report is not recorded. ``advice``: what the owner should do now, when there is something."""

    def __init__(self, why: str, *advice: str) -> None:
        super().__init__(why)
        self.advice = advice


@dataclass(frozen=True)
class Recorded:
    signal: Signal
    action: str  # took, skipped or closed
    price: Optional[float]
    late: bool = False  # a close recorded after the day of its signal


# --- reports ------------------------------------------------------------------------------------------------------


def record_report(
    store: SignalStore, signal_id: str, action: str, price_text: Optional[str], now: datetime
) -> Recorded:
    """Check a report of ``action`` and record it, or raise ``Refused`` and change nothing. ``price_text`` is the
    price as typed; ``None`` for "skipped", which has none."""
    price = None if action == "skipped" else _price(price_text)
    made = store.signal(signal_id)
    if made is None:
        raise Refused(f"there is no signal {signal_id}")
    if made.kind != "published":
        why = {"blocked": "was blocked: it was not to be bought", "baseline": "is a baseline record, not a signal"}
        raise Refused(f"{signal_id} {why[made.kind]}")
    done = {report.action for report in store.reports(signal_id)}
    late = _day(made.created_at) != _day(now)
    if late:
        # Only the close of a position still open: it blocks every new signal until it is reported.
        held = "took" in done and "closed" not in done
        if not (held and action == "closed"):
            advice = (
                "The position you reported is still open and blocks new signals. Once you have sold it, report: "
                f"closed {signal_id} PRICE",
            ) if held else ()
            raise Refused(f"{signal_id} is from an earlier day (India time); after the day of a signal only the close "
                          "of a position you reported taking is accepted", *advice)
    _check(made, action, done, now)
    if price is not None:
        _check_range(made, action, price, price_text)
    store.add_report(signal_id, action, price, now)
    return Recorded(made, action, price, late)


def _price(text: Optional[str]) -> float:
    try:
        price = float(text)
    except (TypeError, ValueError):
        price = math.nan
    if not (math.isfinite(price) and price > 0):
        raise Refused(f"the price must be a number above 0, such as 140.55; got {text!r}")
    return price


def _check_range(made: Signal, action: str, price: float, typed: str) -> None:
    """Refuse a price too far from the signal's limit to be meant. Worked out in decimal, and the range is shown
    rounded inwards to the paisa, so that both ends shown are accepted."""
    limit, exact = Decimal(str(made.limit)), Decimal(str(price))
    highest = limit * (_TOOK_TO if action == "took" else _CLOSED_TO)
    shown = highest.quantize(_PAISA, rounding=ROUND_FLOOR)
    if action == "took":
        lowest = limit * _TOOK_FROM
        fits = lowest <= exact <= highest
        allowed = f"from {lowest.quantize(_PAISA, rounding=ROUND_CEILING)} to {shown}"
        rule = f"{_TOOK_FROM} to {_TOOK_TO} times"
    else:
        fits = exact <= highest  # that it is above 0 is already checked
        allowed = f"above 0 and at most {shown}"
        rule = f"at most {_CLOSED_TO} times"
    if not fits:
        raise Refused(f"the price for {action} must be {allowed} ({rule} the limit of {made.limit:.2f}); "
                      f"got {typed!r}")


def _check(made: Signal, action: str, done: set[str], now: datetime) -> None:
    """What a published signal and the reports already made on it allow."""
    signal_id = made.signal_id
    if done & {"closed", "skipped"}:
        how = "closed" if "closed" in done else "skipped"
        raise Refused(f"{signal_id} is already closed: you reported it {how}")
    if action == "closed":
        # Whatever the system's own record says: it may have expired or closed a signal the owner still held.
        if "took" not in done:
            if _no_longer_takeable(made, now, "took"):
                advice = "It can no longer be reported as taken, so nothing of yours is recorded for it."
            else:
                advice = f"If you bought it, report that first: took {signal_id} PRICE"
            raise Refused(f"you have not reported taking {signal_id}, so there is no position to close", advice)
        return
    if "took" in done:
        raise Refused(f"you already reported taking {signal_id}; report the exit with: closed {signal_id} PRICE")
    why = _no_longer_takeable(made, now, action)
    if why:
        advice = _not_followed(made) if action == "took" and not made.dry_run else ()
        raise Refused(why, *advice)


def _no_longer_takeable(made: Signal, now: datetime, action: str) -> Optional[str]:
    """Why it can no longer be reported with ``action`` (took or skipped), or ``None``.

    A hand-trading "took" is taken on the signal's day until its exit time, whatever the system's own record says:
    the owner may hold a position the system never counted as bought, or already closed, and a real position must be
    watched and must block new signals."""
    if action == "took" and not made.dry_run:
        if now >= made.time_stop:
            return f"{made.signal_id} is past its exit time of {india_time(made.time_stop)} IST"
        return None
    if made.state == "expired" or (made.state == "pending" and now > made.valid_until):
        return f"{made.signal_id} expired: its limit was valid until {india_time(made.valid_until)} IST"
    if made.state in ("exited", "unscored"):
        return f"{made.signal_id} is already closed in the system's record"
    return None


def _not_followed(made: Signal) -> tuple[str, ...]:
    return (
        f"If you bought it and {_IF_HELD}, nothing here follows it: make sure a stop order at {made.stop:.2f} is "
        "waiting at the broker (do not add a second) and manage the position yourself.",
        _ON_CLOSING,
        "If you do not hold it, cancel any order still waiting for it.",
        f"To keep new signals from being published while you hold it, run: {_STOP_COMMAND}",
    )


def after_report(recorded: Recorded, holder: Optional[Holder], now: datetime, settings: SignalSettings) -> list[str]:
    """What the owner is told once a report is recorded: what happens next."""
    made = recorded.signal
    price = "" if recorded.price is None else f" at {recorded.price:.2f}"
    said = f"{recorded.action} {made.signal_id} {made.symbol}{price}"
    if recorded.late:
        lines = [f"Recorded late: {said}. The signal is from {_day(made.created_at).isoformat()}."]
    else:
        lines = [f"Recorded: {said}."]
    if made.dry_run:
        lines.append(f"{DRY_RUN}: this is a dry-run signal.")
    if recorded.action == "took":
        return lines + _who_watches(made, holder, now, settings)
    lines.append("No new alert about it will be made.")
    if made.dry_run:
        return lines
    if recorded.action == "skipped":
        return lines + [
            "If a buy order for it is still waiting at the broker, cancel it.",
            "If you do not hold it, cancel any stop order still waiting for it.",
        ]
    return lines + ["Check at your broker: cancel any stop order still waiting for it, and any unfilled buy order."]


def _who_watches(made: Signal, holder: Optional[Holder], now: datetime, settings: SignalSettings) -> list[str]:
    closes = datetime.combine(_day(made.created_at), settings.close_at, tzinfo=_IST)
    wanted = DRY_RUN_RUN if made.dry_run else HAND_TRADING_RUN
    if now >= closes:
        why = f"the system stops watching at {settings.close_at:%H:%M} IST"
    elif holder is None:
        why = "no run holds the lock"
    elif holder.pid is None:
        why = "the lock file cannot be read, so no run can be seen"
    elif holder.doing == RECORD:
        why = f"PID {holder.pid} holds the lock and only records"
    elif holder.doing != wanted:
        mine = "dry-run" if made.dry_run else "hand-trading"
        why = (f"the run holding the lock (PID {holder.pid}) is a {_NAMES[holder.doing]}, which does not watch "
               f"{mine} signals")
    else:
        where = "prints them on its console" if made.dry_run else "sends them to your phone and prints them"
        lines = [
            f"The {_NAMES[wanted]} (PID {holder.pid}) {where}: YOUR LEVELS, the stop and target for your price, "
            "should follow within a minute.",
            "If they do not, nothing is watching (a window that was closed can leave its lock behind).",
        ]
        if not made.dry_run:
            lines.append(f"Until they arrive, if you {_IF_HELD}, keep a stop order waiting at the broker; the "
                         f"signal's stop is {made.stop:.2f}.")
        return lines
    lines = [f"NOTHING IS WATCHING this position: {why}. No levels and no alerts will come."]
    if made.dry_run:
        return lines
    lines += [
        f"If you {_IF_HELD}: make sure a stop order is waiting at the broker (the signal's stop is {made.stop:.2f}; "
        "do not add a second) and manage the position yourself.",
        _ON_CLOSING,
    ]
    if now < closes:
        lines.append("To be watched, start: python -m app.signals run --hand-trading")
    return lines


# --- open positions -----------------------------------------------------------------------------------------------


def position_reminders(store: SignalStore, now: datetime, dry_run: bool) -> list[str]:
    """A line for each position of this mode the owner reported and has not reported closed: it blocks every new
    signal."""
    lines = []
    for position in store.open_positions(dry_run):
        made = store.signal(position.signal_id)
        said = (f"You reported taking {position.signal_id} and have not reported closing it: new signals are blocked. "
                f"Once you have sold it, report: closed {position.signal_id} PRICE")
        if made is not None and _day(made.created_at) != _day(now):
            said += f"  (It is from an earlier day: nothing watches it, so if you {_IF_HELD}, manage it yourself.)"
        lines.append(said)
    return lines


# --- status -------------------------------------------------------------------------------------------------------


def status_lines(
    store: SignalStore, kill_flag: Path, holder: Optional[Holder], telegram: bool, now: datetime
) -> list[str]:
    """What is running, what stops new signals, and today's decisions and signals. Only reads."""
    today = _day(now)
    lines = [
        f"Status at {india_time(now)} IST on {today.isoformat()}",
        _running(holder),
        "Kill switch: ON, no new signal is published (resume lifts it)" if kill_is_on(kill_flag) else
        "Kill switch: off",
        "Telegram: configured (not tried here; test-alert tries it)" if telegram else
        "Telegram: not configured, so hand trading cannot start",
    ]
    decisions = store.decisions(today)
    counts = Counter(record.status for record in decisions)
    total = f"Decisions today: {len(decisions)}"
    if decisions:
        total += " (" + ", ".join(f"{name} {counts[name]}" for name in ("published", "blocked", "no_trade")) + ")"
    lines.append(total)
    reasons = Counter(
        (record.status, record.reason.split(";")[0]) for record in decisions if record.status != "published"
    )
    lines += [f"  {status}  {reason}  x{number}" for (status, reason), number in reasons.most_common()]
    if decisions:
        last = decisions[-1]
        lines.append(f"Last: {india_time(last.at)}  {last.status}  {last.reason}")

    signals = store.signals_on(today)
    shown = [made for made in signals if made.kind != "baseline"]
    lines.append(f"Signals today: {len(shown)}")
    why = {record.signal_id: record.reason for record in decisions if record.status == "blocked"}
    lines += [_signal_line(store, made, why.get(made.signal_id)) for made in shown]
    if len(signals) > len(shown):
        lines.append(f"  and {len(signals) - len(shown)} baseline record(s), followed for comparison only")

    for position in store.open_positions():
        made = store.signal(position.signal_id)
        mode = "" if made is None else f" ({_mode(made)})"
        old = "" if made is not None and _day(made.created_at) == today else ", from an earlier day"
        price = "" if position.price is None else f" at {position.price:.2f}"
        lines.append(f"Reported taken and not closed: {position.signal_id}{price}{mode}{old}: it blocks new signals "
                     f"until you report closed {position.signal_id} PRICE")
    return lines


def _running(holder: Optional[Holder]) -> str:
    if holder is None:
        return "Nothing is watching: no run holds the lock"
    if holder.pid is None:
        return "The lock file cannot be read: assume nothing is watching"
    if holder.doing == RECORD:
        return f"Lock held by record, PID {holder.pid}: nothing is watching"
    return (f"Lock held by a {_NAMES[holder.doing]}, PID {holder.pid} "
            "(if its window is closed, nothing is watching)")


def _signal_line(store: SignalStore, made: Signal, blocked_by: Optional[str]) -> str:
    what = made.kind if blocked_by is None else f"blocked: {blocked_by.split(';')[0]}"
    system = made.state
    if made.fill_price is not None:
        system += f", filled {made.fill_price:.2f}"
    if made.exit_price is not None:
        system += f", out {made.exit_price:.2f}"
    if made.exit_reason:
        system += f" ({made.exit_reason})"
    reported = ", ".join(
        report.action if report.price is None else f"{report.action} {report.price:.2f}"
        for report in store.reports(made.signal_id)
    )
    line = (f"  {made.signal_id}  {what}  {_mode(made)}  {made.symbol}  limit {made.limit:.2f}  "
            f"stop {made.stop:.2f}  target {made.target:.2f}  system: {system}")
    return line + (f"  you: {reported}" if reported else "")


def _mode(made: Signal) -> str:
    return "DRY RUN" if made.dry_run else "hand trading"


def _day(moment: datetime) -> date:
    return moment.astimezone(_IST).date()
