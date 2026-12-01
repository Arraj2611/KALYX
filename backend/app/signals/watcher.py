"""Following open signals after they are made: whether they fill, when they exit, and what the owner is told.

Nothing here places an order. Two records are kept apart. The system's own (every kind of signal): bought at the ask
while the limit is valid, sold at the bid on the first exit that holds. The owner's (published signals only): from
the price they reported paying, with their own stop and target. Alerts go only to the owner of a published signal,
on the owner's track once they reported taking it, else on the system's track; a report of skipping or closing ends
them. Blocked and baseline signals are followed by the same rules without a word.

A price is never invented: without a bid there is no exit, and a quote whose option has not traded within the stale
time (or with no trade time) has neither bid nor ask. Without a known index (missing, or frozen while options
trade) the index level is not judged, but stop and target still are. Each outage of the option's price, and each
of the index, is said when it starts and when it ends.
Each change to a signal is written together with the alerts that tell of it, so neither is kept without the other,
and a system fill or exit with the quote and index it was judged on. An alert about a signal is not sent after the
close of the signal's day.
Alerts are sent by an ``AlertSender``; in the background it never holds up the watching. Only the watcher uses the
market data client.

A watcher belongs to one mode, dry run or hand trading. It follows, tells of and sends only what is that mode's. The
one exception: whatever an earlier day left open is closed, silently when it is the other mode's.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Literal, Optional, Sequence
from zoneinfo import ZoneInfo

from app.signals import notify
from app.signals.models import Clock, DataError, MarketData, Quote
from app.signals.settings import SignalSettings
from app.signals.store import Alert, MarketSeen, Outgoing, Signal, SignalStore

_IST = ZoneInfo("Asia/Kolkata")
_OPEN = ("pending", "filled")
_EXITS = frozenset({"invalidated", "stop", "target", "time_exit"})  # one of these a signal and track

_RETRY_SECONDS = (5, 10, 20, 30)  # after the 1st, 2nd, 3rd and every later failure in a row
_PING_SECONDS = 60  # while alerts are not known to arrive and none is waiting
_IDLE_SECONDS = 1.0  # the background sender looks for new alerts at least this often
_LATE_SECONDS = 60  # an alert sent this long after it was made says so
_NIFTY_TICK = Decimal("0.05")  # the price step of NIFTY options, when the instrument list cannot be had

Mode = Literal["system", "owner", "silent"]


# --- sending ------------------------------------------------------------------------------------------------------


class AlertSender:
    """Sends the alerts of its mode waiting in the store, oldest first, and records each attempt.

    A failure stops the round, so no alert overtakes an earlier one, and the next round waits longer each time.
    While no delivery is known to have arrived and nothing waits, it pings. ``alerts_ok`` is the result of the last
    real attempt: false until one arrives. In the background it runs on its own thread and never uses market data.
    """

    def __init__(self, store: SignalStore, notifier, clock: Clock, out: Callable[[str], None], *,
                 dry_run: bool, background: bool) -> None:
        self._dry_run = dry_run
        self._store = store
        self._notifier = notifier
        self._clock = clock
        self._out = out
        self._ok: Optional[bool] = None
        self._failures = 0
        self._next_try: Optional[datetime] = None
        # The first alert (on a start, the restart announcement) is the first real test; a ping only follows it.
        self._next_ping: Optional[datetime] = clock() + timedelta(seconds=_PING_SECONDS)
        self._shown: set[int] = set()  # alerts shown on the console while held back behind a failed one
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        if background:
            self._thread = threading.Thread(target=self._loop, name="alert-sender", daemon=True)
            self._thread.start()

    def alerts_ok(self) -> bool:
        return self._ok is True

    def arrived(self) -> None:
        """A message just reached the phone (a test message sent elsewhere): the wait after earlier failures is over,
        so what waits, such as a signal about to be published, goes at once."""
        self._ok = True
        self._failures = 0
        self._next_try = None
        self.wake()

    def wake(self) -> None:
        """New alerts are waiting: in the background, look now; otherwise send them before returning."""
        if self._thread is None:
            self.pump()
        else:
            self._wake.set()

    def pump(self, *, now_or_never: bool = False) -> None:
        """One round. ``now_or_never`` tries what waits even before the wait after a failure is over."""
        try:
            self._round(now_or_never)
        except Exception as error:  # its text could hold anything, so only its type
            self._say(f"{notify.india_time(self._clock())}  alert sending failed: {type(error).__name__}")

    def close(self, wait_seconds: float) -> list[str]:
        """Try once more to send what waits, waiting at most ``wait_seconds``; one line for each alert still not
        delivered. Those stay in the store and are tried again on the next start."""
        if self._thread is None:
            self.pump(now_or_never=True)
        else:
            self._stop.set()
            self._wake.set()
            self._thread.join(wait_seconds)
        return [
            f"Not delivered: {alert.kind} {alert.signal_id or '-'} ({alert.track}), made at "
            f"{notify.india_time(alert.at)} IST"
            for alert in self._store.undelivered_alerts(self._dry_run)
        ]

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.pump()
            self._wake.wait(_IDLE_SECONDS)
            self._wake.clear()
        self.pump(now_or_never=True)

    def _round(self, now_or_never: bool) -> None:
        now = self._clock()
        waiting = self._store.undelivered_alerts(self._dry_run)
        if not waiting:
            if self._ok is not True and now >= self._next_ping:
                self._ok = bool(self._notifier.ping())
                self._next_ping = self._clock() + timedelta(seconds=_PING_SECONDS)
            return
        if not now_or_never and self._next_try is not None and now < self._next_try:
            self._show_held_back(waiting[1:], now)  # the first is the one that did not arrive, already shown
            return
        for position, alert in enumerate(waiting):
            if self._stop.is_set() and not now_or_never:
                return
            if _out_of_date(alert, now):
                self._store.drop_alert(alert.id, now)
                self._say(f"{notify.india_time(now)}  alert not sent, out of date: {alert.kind} {alert.signal_id}")
                continue
            delivered = bool(self._notifier.send(_with_lateness(alert, now)))
            self._store.mark_delivery(alert.id, delivered, self._clock())
            self._ok = delivered
            if not delivered:
                self._failures += 1
                wait = _RETRY_SECONDS[min(self._failures, len(_RETRY_SECONDS)) - 1]
                self._next_try = self._clock() + timedelta(seconds=wait)
                self._next_ping = self._next_try
                self._show_held_back(waiting[position + 1:], now)
                return
        self._failures = 0
        self._next_try = None

    def _show_held_back(self, later: Sequence[Alert], now: datetime) -> None:
        """Alerts waiting behind one that did not arrive are not tried, so that none overtakes it; while the phone
        cannot be reached, each is shown on the console once, so that the console still has every alert."""
        for alert in later:
            if alert.id in self._shown or _out_of_date(alert, now):
                continue
            self._shown.add(alert.id)
            self._say(f"!!! NOT YET SENT to your phone (waiting behind an alert that did not arrive):\n"
                      f"{_with_lateness(alert, now)}")

    def _say(self, text: str) -> None:
        try:
            self._out(text)
        except Exception:  # a console that fails must not stop the sending
            pass


def _out_of_date(alert: Alert, now: datetime) -> bool:
    """Past its stale time, or about a signal and made on an earlier day: what it asked for was for that day."""
    if alert.stale_after is not None and now > alert.stale_after:
        return True
    return bool(alert.signal_id) and _day(alert.at) < _day(now)


def _with_lateness(alert: Alert, now: datetime) -> str:
    if (now - alert.at).total_seconds() <= _LATE_SECONDS:
        return alert.text
    made = alert.at.astimezone(_IST)
    return f"{alert.text}\n(Sent late: made at {made:%H:%M:%S} IST on {made:%d-%b}.)"


# --- watching -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Market:
    """What one tick saw. ``None`` for what could not be had."""

    now: datetime
    quotes: dict[str, Optional[Quote]]
    index: Optional[float]  # None when missing or frozen


@dataclass(frozen=True)
class _Followed:
    signal: Signal
    mode: Mode
    paid: Optional[float]  # the owner's reported price, on the owner's track

    @property
    def track(self) -> Optional[str]:
        return None if self.mode == "silent" else self.mode


class Watcher:
    """``tick`` follows every open signal once; ``announce_restart`` says once what is open. ``watching`` is
    whether the last tick found anything to quote."""

    def __init__(self, data: MarketData, store: SignalStore, notifier, clock: Clock, settings: SignalSettings, *,
                 dry_run: bool, background: bool = False, out: Callable[[str], None] = print) -> None:
        self._dry_run = dry_run
        self._data = data
        self._store = store
        self._clock = clock
        self._settings = settings
        self._out = out
        self._sender = AlertSender(store, notifier, clock, out, dry_run=dry_run, background=background)
        self._first_seen: dict[str, datetime] = {}  # signal id: when it was first quoted by this watcher
        self._last_bid: dict[str, datetime] = {}  # signal id: when its option last had a bid
        self._index_value: Optional[float] = None  # the last index seen, and when it last changed
        self._index_changed_at: Optional[datetime] = None
        self._index_good_at: Optional[datetime] = None  # when the index was last known to be live
        self._ticks: dict[str, Decimal] = {}  # symbol: price step, from the instrument list
        self._lists_read: set[date] = set()  # the instrument list is asked for at most once a day
        self._no_tick_said: set[str] = set()
        self._last_heartbeat: Optional[datetime] = None
        self._announced = False
        self.watching = False

    def alerts_ok(self) -> bool:
        """Whether the last real attempt to deliver an alert arrived."""
        return self._sender.alerts_ok()

    def alerts_arrived(self) -> None:
        """A test message sent elsewhere arrived: send what waits now, without the wait after earlier failures."""
        self._sender.arrived()

    def close(self, wait_seconds: float) -> list[str]:
        """Stop sending, after one more try bounded by ``wait_seconds``; a line for each alert not delivered."""
        return self._sender.close(wait_seconds)

    def announce_restart(self) -> None:
        """Close what an earlier day left open, then say what is being watched. Only the first call does it."""
        if self._announced:
            return
        self._announced = True
        now = self._clock()
        self._close_earlier_days(now)
        visible = [f.signal for f in self._followed(now) if self._visible(f, now)]
        self._store.queue_alerts(
            [self._outgoing("", "all", "restarted", notify.msg_restarted(visible), now, once=False)]
        )
        self._last_heartbeat = now
        self._sender.wake()

    def tick(self) -> None:
        now = self._clock()
        self._close_earlier_days(now)
        followed = self._followed(now)
        quoted = [f for f in followed if self._quoted(f, now)]
        market = self._look(quoted, now)
        watched = {f.signal.signal_id for f in quoted}
        for seen in (self._first_seen, self._last_bid):
            for gone in seen.keys() - watched:
                del seen[gone]
        after = [self._follow(f, market) for f in followed]
        self._heartbeat([f.signal for f in after if self._visible(f, now)], now)
        self.watching = any(self._quoted(f, now) for f in after)
        self._sender.wake()

    # --- what is followed -----------------------------------------------------------------------------------------

    def _followed(self, now: datetime) -> list[_Followed]:
        """Every open signal of this mode, and every published one of today: a closed one may still owe its limit
        notice, and the owner may hold one the system never filled."""
        today = _day(now)
        found = {s.signal_id: s for s in self._store.open_signals(self._dry_run)}
        for made in self._store.signals_on(today, "published", self._dry_run):
            found.setdefault(made.signal_id, made)
        return [self._mode(made) for made in sorted(found.values(), key=lambda s: (s.created_at, s.signal_id))]

    def _mode(self, made: Signal) -> _Followed:
        if made.kind != "published":
            return _Followed(made, "silent", None)
        reports = self._store.reports(made.signal_id)  # written by the owner's commands, so read every time
        actions = {report.action for report in reports}
        if actions & {"skipped", "closed"}:
            return _Followed(made, "silent", None)
        took = [report for report in reports if report.action == "took"]
        if took:
            return _Followed(made, "owner", took[-1].price)
        return _Followed(made, "system", None)

    def _owner_open(self, f: _Followed, now: datetime) -> bool:
        made = f.signal
        return f.mode == "owner" and _day(made.created_at) == _day(now) and now < self._at(made, self._settings.close_at)

    def _quoted(self, f: _Followed, now: datetime) -> bool:
        return f.signal.state in _OPEN or self._owner_open(f, now)

    def _visible(self, f: _Followed, now: datetime) -> bool:
        """Open, and something the owner hears about."""
        return (f.mode == "system" and f.signal.state in _OPEN) or self._owner_open(f, now)

    def _look(self, quoted: Sequence[_Followed], now: datetime) -> _Market:
        """Each symbol once, and the index once. What cannot be had is ``None`` and the rest goes on."""
        quotes: dict[str, Optional[Quote]] = {}
        for symbol in dict.fromkeys(f.signal.symbol for f in quoted):
            try:
                quotes[symbol] = self._data.quote(symbol)
            except DataError:
                quotes[symbol] = None
        index = None
        if quoted:
            try:
                index = self._data.index_price()
            except DataError:
                index = None
            index = self._live_index(index, quotes, now)
        return _Market(now, quotes, index)

    def _live_index(self, index: Optional[float], quotes: dict[str, Optional[Quote]], now: datetime) -> Optional[float]:
        """The index, or ``None`` when it is missing or frozen. Frozen: unchanged for the lost-data time while an
        option still traded that long after the index last moved. When options are quiet too, it is not frozen."""
        if index is None:
            return None
        if index != self._index_value:
            self._index_value, self._index_changed_at, self._index_good_at = index, now, now
            return index
        lost = timedelta(seconds=self._settings.data_lost_seconds)
        traded = max((q.last_trade_time for q in quotes.values() if q is not None and q.last_trade_time is not None),
                     default=None)
        if now - self._index_changed_at >= lost and traded is not None and traded - self._index_changed_at >= lost:
            self._index_good_at = self._index_changed_at
            return None
        self._index_good_at = now
        return index

    # --- one signal -----------------------------------------------------------------------------------------------

    def _follow(self, f: _Followed, market: _Market) -> _Followed:
        made, track, now = f.signal, f.track, market.now
        raw = market.quotes.get(made.symbol)
        quote = raw if self._fresh(raw, now) else None  # a frozen quote has no bid and no ask
        bid = None if quote is None else quote.bid
        sent = self._store.alert_kinds(made.signal_id, track) if track else set()
        alerts: list[Outgoing] = []
        closes = self._at(made, self._settings.close_at)

        def say(kind: str, text: str, stale_after: Optional[datetime] = None) -> None:
            # Not sent after the close of the signal's day: what it asks for was for that day.
            if track and kind not in sent:
                sent.add(kind)
                alerts.append(self._outgoing(made.signal_id, track, kind, text, now,
                                             closes if stale_after is None else min(stale_after, closes)))

        def seen(event: str) -> MarketSeen:
            return MarketSeen(event, now, *((None,) * 4 if raw is None else (
                raw.received_at, raw.last_trade_time, raw.bid, raw.ask)), market.index)

        system = f.mode == "system"
        if system and made.state == "pending" and now <= made.valid_until:
            say("signal", notify.msg_signal(made), stale_after=made.valid_until)
        if self._quoted(f, now):
            self._lost_data(made, bid, market, sent, say)

        # The system's own record.
        changed: dict = {}
        if made.state == "pending":
            ask = None if quote is None else quote.ask
            if (ask is not None and ask <= made.limit and now <= made.valid_until
                    and quote.received_at <= made.valid_until):
                changed = dict(state="filled", fill_price=ask)
                made = self._save(made, changed, alerts, seen("fill"))
            elif now > made.valid_until:
                changed = dict(state="expired")
                if system:
                    say("expired", notify.msg_expired(made))
                made = self._save(made, changed, alerts)
        if made.state == "filled":
            reason = None if bid is None else self._exit_reason(made, made.stop, made.target, bid, market.index)
            if reason is None and bid is not None and now >= made.time_stop:
                reason = "time"
            if system:
                self._time_and_exit_alerts(made, reason, bid, market, sent, say, level=None, system_fill=True)
            if reason is not None:
                made = self._save(made, dict(state="exited", exit_price=bid, exit_reason=reason), alerts, seen("exit"))
            elif now >= closes:
                made = self._save(made, dict(state="unscored", exit_reason="data_gap"), alerts, seen("unscored"))
            else:
                made = self._save(made, {}, alerts)
        if system and made.fill_price is not None and now > made.valid_until and "limit_ended" not in sent:
            # After an exit alert, no word about a stop order: that alert already said what to do with a position.
            build = notify.msg_limit_ended_after_exit if sent & _EXITS else notify.msg_limit_ended
            say("limit_ended", build(made))

        # The owner's own trade.
        if self._owner_open(f, now):
            self._follow_owner(f, made, bid, market, sent, say)
        self._save(made, {}, alerts)
        return replace(f, signal=made)

    def _follow_owner(self, f, made, bid, market, sent, say) -> None:
        stop, target = self._owner_levels(made, f.paid)
        if f.paid is not None:
            say("levels", notify.msg_owner_levels(made, f.paid, stop, target))
        reason = None if bid is None else self._exit_reason(made, stop, target, bid, market.index)
        self._time_and_exit_alerts(made, reason, bid, market, sent, say, level=(stop, target), system_fill=False)

    def _time_and_exit_alerts(self, made, reason, bid, market, sent, say, *, level, system_fill) -> None:
        now = market.now
        if self._at(made, self._settings.warn_at) <= now < made.time_stop:
            say("time_warning", notify.msg_time_warning(made, system_fill=system_fill))
        if sent & _EXITS:
            return
        stop, target = level if level is not None else (None, None)
        if reason == "invalidated":
            say("invalidated", notify.msg_invalidated(made, market.index, now, system_fill=system_fill))
        elif reason == "stop":
            say("stop", notify.msg_stop(made, bid, _seen(market, made), level=stop, system_fill=system_fill))
        elif reason == "target":
            say("target", notify.msg_target(made, bid, _seen(market, made), level=target, system_fill=system_fill))
        elif now >= made.time_stop:
            seen = None if bid is None else _seen(market, made)
            say("time_exit", notify.msg_time_exit(made, bid, seen, system_fill=system_fill))

    def _lost_data(self, made: Signal, bid: Optional[float], market: _Market, sent: set, say) -> None:
        """Each outage is said when it starts and when it ends, as kinds numbered by outage. The option's price is
        lost once it had no bid for the set time, also when that time passed between two ticks. The index is lost
        likewise (missing or frozen); that is said only while the option's own price still comes in, since the
        option's loss already says that no alert can be relied on."""
        now, lost = market.now, timedelta(seconds=self._settings.data_lost_seconds)
        first = self._first_seen.setdefault(made.signal_id, now)
        option_lost = _outage(sent, "data_lost", "data_back")
        if not option_lost and now - self._last_bid.setdefault(made.signal_id, now) >= lost:
            option_lost = _number(sent, "data_lost") + 1
            say(f"data_lost:{option_lost}", notify.msg_data_lost(made))
        if bid is not None:
            if option_lost:
                say(f"data_back:{option_lost}", notify.msg_data_back(made))
                option_lost = 0
            self._last_bid[made.signal_id] = now

        index_lost = _outage(sent, "index_lost", "index_back")
        if market.index is not None:
            if index_lost:
                say(f"index_back:{index_lost}", notify.msg_index_back(made))
            return
        good = max(first, self._index_good_at or first)
        if not index_lost and not option_lost and bid is not None and now - good >= lost:
            say(f"index_lost:{_number(sent, 'index_lost') + 1}", notify.msg_index_lost(made))

    @staticmethod
    def _exit_reason(made: Signal, stop: float, target: float, bid: float, index: Optional[float]) -> Optional[str]:
        """The first that holds: the index at or past the level that proves the signal wrong (judged only when the
        index is known), the stop, the target. Time is the caller's."""
        if index is not None and (index <= made.invalidation if made.direction == "UP" else index >= made.invalidation):
            return "invalidated"
        if bid <= stop:
            return "stop"
        if bid >= target:
            return "target"
        return None

    def _owner_levels(self, made: Signal, paid: Optional[float]) -> tuple[float, float]:
        """Stop the set fraction below the price paid, down to the tick; target the set multiple of that risk
        above it. Without a price, the signal's own."""
        if paid is None:
            return made.stop, made.target
        tick = self._tick(made)
        price = Decimal(str(paid))
        stop = _to_tick(price * (1 - Decimal(str(self._settings.stop_pct))), tick, ROUND_FLOOR)
        target = _to_tick(price + Decimal(str(self._settings.target_r)) * (price - stop), tick, ROUND_HALF_UP)
        return float(stop), float(target)

    def _tick(self, made: Signal) -> Decimal:
        """From the instrument list, asked for at most once a day: a list that cannot be had must not be fetched
        again on every tick. Without it, the NIFTY option tick."""
        day = _day(made.created_at)
        if made.symbol not in self._ticks and day not in self._lists_read:
            self._lists_read.add(day)
            try:
                for contract in self._data.contracts(day):
                    self._ticks.setdefault(contract.symbol, Decimal(str(contract.tick)))
            except DataError:
                pass
        tick = self._ticks.get(made.symbol)
        if tick is None:
            if made.signal_id not in self._no_tick_said:
                self._no_tick_said.add(made.signal_id)
                self._say(f"{notify.india_time(self._clock())}  {made.signal_id}: no price step for {made.symbol} "
                          f"in the instrument list; your levels use {_NIFTY_TICK}")
            return _NIFTY_TICK
        return tick

    def _outgoing(self, signal_id: str, track: str, kind: str, text: str, now: datetime,
                  stale_after: Optional[datetime] = None, once: bool = True) -> Outgoing:
        return Outgoing(signal_id, track, kind, text, now, self._dry_run, stale_after, once)

    def _fresh(self, quote: Optional[Quote], now: datetime) -> bool:
        """Whether a quote can be acted on: its option traded within the stale time. A quote that stopped changing
        is not a price."""
        if quote is None or quote.last_trade_time is None:
            return False
        return now - quote.last_trade_time <= timedelta(seconds=self._settings.stale_seconds)

    def _save(self, made: Signal, changed: dict, alerts: list[Outgoing], seen: Optional[MarketSeen] = None) -> Signal:
        """Write the change, the market it was judged on and the alerts queued so far in one transaction."""
        if changed:
            self._store.update_signal(made.signal_id, alerts=list(alerts), seen=seen, **changed)
            made = replace(made, **changed)
        elif alerts:
            self._store.queue_alerts(list(alerts))
        alerts.clear()
        return made

    # --- the day --------------------------------------------------------------------------------------------------

    def _close_earlier_days(self, now: datetime) -> None:
        """A signal still open from an earlier day can no longer be followed: unfilled, it expired; filled, it is
        unscored for the gap. Both modes' are closed; the owner is told once of a published one of this mode."""
        today = _day(now)
        for made in self._store.open_signals():
            if _day(made.created_at) >= today:
                continue
            track = self._mode(made).track if made.dry_run == self._dry_run else None
            sent = self._store.alert_kinds(made.signal_id, track) if track else set()
            alerts = []
            if made.state == "pending":
                changed = dict(state="expired")
                if track and "expired" not in sent:
                    alerts.append(self._outgoing(made.signal_id, track, "expired", notify.msg_expired(made), now))
            else:
                changed = dict(state="unscored", exit_reason="data_gap")
                if track and not sent & _EXITS:
                    text = notify.msg_time_exit(made, system_fill=track == "system")
                    alerts.append(self._outgoing(made.signal_id, track, "time_exit", text, now))
            self._store.update_signal(made.signal_id, alerts=alerts, **changed)

    def _heartbeat(self, visible: list[Signal], now: datetime) -> None:
        if not visible:
            self._last_heartbeat = None
            return
        if self._last_heartbeat is None:
            self._last_heartbeat = now  # the signal itself has just been sent
            return
        every = timedelta(minutes=self._settings.heartbeat_minutes)
        if now - self._last_heartbeat >= every:
            self._store.queue_alerts([self._outgoing(
                "", "all", "watching", notify.msg_watching(visible), now, stale_after=now + every, once=False
            )])
            self._last_heartbeat = now

    def _at(self, made: Signal, moment: time) -> datetime:
        """That India time on the signal's day."""
        return datetime.combine(_day(made.created_at), moment, tzinfo=_IST)

    def _say(self, text: str) -> None:
        try:
            self._out(text)
        except Exception:
            pass


def _number(sent: set, kind: str) -> int:
    """How many outages of this kind were said."""
    return sum(1 for said in sent if said.startswith(f"{kind}:"))


def _outage(sent: set, lost: str, back: str) -> int:
    """The number of the outage under way, or 0."""
    started = _number(sent, lost)
    return started if started > _number(sent, back) else 0


def _day(moment: datetime) -> date:
    return moment.astimezone(_IST).date()


def _seen(market: _Market, made: Signal) -> datetime:
    """When the quote shown was received."""
    quote = market.quotes.get(made.symbol)
    return market.now if quote is None else quote.received_at


def _to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (price / tick).to_integral_value(rounding=rounding) * tick
