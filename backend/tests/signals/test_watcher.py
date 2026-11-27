"""The watcher: what happens to each open signal, and which alerts reach the owner.

The market is a fake, the clock moves only when told, and alerts go to a fake notifier, sent at once on the same
thread unless a test says otherwise. Everything is written under ``tmp_path``.
"""

import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.signals.models import Contract, DataError, Quote
from app.signals.settings import load_settings
from app.signals.store import Signal, SignalStore
from app.signals.watcher import Watcher
from harness.clock import ControlledClock
from tests.signals.fakes import FakeData

BACKEND = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(BACKEND / "config" / "signals.yaml")
IST = ZoneInfo("Asia/Kolkata")
EXPIRY = date(2026, 12, 1)
CALL, PUT = "NIFTY26D0125800CE", "NIFTY26D0125600PE"
OWN_FILL = "This is based on the system's own fill"


def ist(hour: int, minute: int, second: int = 0, day: int = 27) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


MADE = ist(9, 36, 30)
VALID_UNTIL = ist(9, 39, 30)


def signal(signal_id: str = "20261127-0936-01", **changed) -> Signal:
    """A live published call: limit 140.55, stop 91.35, target 238.95, wrong if NIFTY <= 25620."""
    values = dict(
        signal_id=signal_id, kind="published", state="pending", dry_run=False, settings_version=SETTINGS.version,
        created_at=MADE, direction="UP", symbol=CALL, expiry=EXPIRY, strike=25800.0, side="BUY", limit=140.55,
        stop=91.35, target=238.95, invalidation=25620.0, valid_until=VALID_UNTIL, time_stop=ist(15, 10),
        lot_size=65, quantity=65, premium_total=9135.75, loss_at_stop=3198.0, delta=0.41, iv=0.12,
        spread_pct=0.07, reasons=("breakout",),
    )
    values.update(changed)
    return Signal(**values)


def put(signal_id: str = "20261127-0936-02", **changed) -> Signal:
    values = dict(direction="DOWN", symbol=PUT, strike=25600.0, invalidation=25760.0)
    values.update(changed)
    return signal(signal_id, **values)


def quote(symbol: str, at: datetime, bid=140.45, ask=140.55, traded: datetime = None) -> Quote:
    """Last traded a second before ``at`` unless ``traded`` says when."""
    return Quote(symbol=symbol, last_price=140.5, bid=bid, ask=ask, bid_qty=650.0, ask_qty=325.0,
                 open_interest=50_000.0, volume=9_000.0,
                 last_trade_time=at - timedelta(seconds=1) if traded is None else traded, received_at=at)


class FakeNotifier:
    """Answers each send or ping with the next of ``results``, then with ``answer()``. A send may be made to wait on
    ``gate``. ``sent`` has every text it was asked to send, delivered or not."""

    def __init__(self, *results, answer=lambda: True) -> None:
        self.results = list(results)
        self.answer = answer
        self.sent: list[str] = []
        self.sent_at: list[datetime] = []  # by ``clock``, once it is given
        self.clock = None
        self.pings = 0
        self.gate = None
        self.healthy = True

    def send(self, text: str) -> bool:
        if self.gate is not None:
            self.gate.wait()
        self.sent.append(text)
        if self.clock is not None:
            self.sent_at.append(self.clock())
        return self._result()

    def ping(self) -> bool:
        self.pings += 1
        return self._result()

    def _result(self) -> bool:
        result = self.results.pop(0) if self.results else self.answer()
        self.healthy = result
        return result


class CountingData(FakeData):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.asked: list[str] = []
        self.list_asked = 0
        self.list_fails = False

    def contracts(self, day):
        self.list_asked += 1
        if self.list_fails:
            raise DataError("instrument list: timeout")
        return super().contracts(day)

    def quote(self, symbol):
        self.asked.append(symbol)
        return super().quote(symbol)

    def index_price(self):
        self.asked.append("index")
        return super().index_price()


class Watch:
    """A watcher on a fake market, with the store in ``tmp_path``."""

    def __init__(self, tmp_path: Path, *signals: Signal, at: datetime = MADE, notifier=None, background=False,
                 dry_run=False):
        self.path = tmp_path
        self.dry_run = dry_run
        self.clock = ControlledClock(at)
        self.data = CountingData(
            contracts=[Contract(CALL, "CE", 25800.0, EXPIRY, 65, 0.05), Contract(PUT, "PE", 25600.0, EXPIRY, 65, 0.05)],
            index_price=25690.0,
            quotes={CALL: quote(CALL, at), PUT: quote(PUT, at)},
        )
        self.store = SignalStore(tmp_path / "signals.db")
        for made in signals:
            self.store.add_signal(made)
            if made.kind == "published" and made.state != "pending":  # as if told when its limit ended
                self.store.add_alert(made.signal_id, "system", "limit_ended", made.valid_until, True)
        self.notifier = notifier or FakeNotifier()
        self.notifier.clock = self.clock
        self.index_moves = True  # by 0.05 at each move, as a live index does; a frozen one is a fault
        self.traded = None  # when every option last traded; None: just before each move
        self.printed: list[str] = []
        self.watcher = self.make(background)

    def make(self, background=False) -> Watcher:
        return Watcher(self.data, self.store, self.notifier, self.clock, SETTINGS, dry_run=self.dry_run,
                       background=background, out=self.printed.append)

    def at(self, moment: datetime, symbol: str = CALL, index="same", **prices) -> None:
        """Move to ``moment``, where ``symbol`` is quoted with ``prices`` (bid, ask), seen at that moment."""
        self.clock.set(moment)
        for name, answer in list(self.data.quotes.items()):
            if isinstance(answer, Quote):
                self.data.quotes[name] = quote(name, moment, answer.bid, answer.ask, self.traded)
        if prices:
            self.data.quotes[symbol] = quote(symbol, moment, **{"bid": 140.45, "ask": 140.55, **prices},
                                             traded=self.traded)
        if index != "same":
            self.data.index = index
        elif self.index_moves and self.data.index is not None:
            self.data.index = round(self.data.index + (0.05 if round(self.data.index * 20) % 2 == 0 else -0.05), 2)

    def tick(self, moment: datetime = None, **market) -> None:
        if moment is not None or market:
            self.at(self.clock() if moment is None else moment, **market)
        self.watcher.tick()

    def walk(self, until: datetime, step: int = 10, **market) -> None:
        """Tick every ``step`` seconds up to ``until``: closer than the 30 seconds after which data counts as lost."""
        while self.clock() + timedelta(seconds=step) <= until:
            self.tick(self.clock() + timedelta(seconds=step), **market)
        if self.clock() < until:
            self.tick(until, **market)

    def said(self) -> list[str]:
        """The first line of each message sent, without the test messages."""
        return [text.splitlines()[0] for text in self.notifier.sent]

    def heads(self) -> list[str]:
        """The first word or two of each message: what kind of alert it was."""
        return [_head(text) for text in self.notifier.sent]

    def signal(self, signal_id: str = "20261127-0936-01") -> Signal:
        return self.store.signal(signal_id)


def _head(text: str) -> str:
    first = text.splitlines()[0]
    for head in ("SIGNAL", "EXPIRED", "LIMIT ENDED", "TARGET", "STOP", "INDEX LEVEL", "INDEX DATA LOST",
                 "INDEX DATA BACK", "TIME WARNING", "TIME EXIT", "DATA LOST", "DATA BACK", "YOUR LEVELS", "Watching",
                 "Watcher restarted"):
        if first.startswith(head):
            return head
    return first


def marked_heads(watch) -> list[str]:
    """``heads``, looking past the dry-run line."""
    return [_head(text.removeprefix("DRY RUN, do not trade\n")) for text in watch.notifier.sent]


def filled(signal_id: str = "20261127-0936-01", **changed) -> Signal:
    return signal(signal_id, state="filled", fill_price=140.55, **changed)


# --- the signal and its fill --------------------------------------------------------------------------------------


def test_a_published_signal_is_sent_once_while_its_limit_is_valid(tmp_path):
    watch = Watch(tmp_path, signal())

    watch.tick()
    watch.tick(MADE + timedelta(seconds=3))

    assert watch.heads() == ["SIGNAL"]
    assert "limit 140.55" in watch.notifier.sent[0]


def test_a_pending_signal_fills_at_the_ask_when_it_is_at_or_below_the_limit(tmp_path):
    watch = Watch(tmp_path, signal())

    watch.tick(MADE + timedelta(seconds=3), ask=140.60)
    assert watch.signal().state == "pending"

    watch.tick(MADE + timedelta(seconds=6), ask=140.50)
    assert (watch.signal().state, watch.signal().fill_price) == ("filled", 140.50)


def test_past_valid_until_a_pending_signal_expires_and_says_do_not_buy(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.tick(ask=141.0)
    watch.walk(VALID_UNTIL, ask=141.0)
    assert watch.signal().state == "pending"

    watch.tick(VALID_UNTIL + timedelta(seconds=1), ask=141.0)
    watch.tick(VALID_UNTIL + timedelta(seconds=4), ask=141.0)

    assert watch.signal().state == "expired" and watch.signal().fill_price is None
    assert watch.heads() == ["SIGNAL", "EXPIRED"]
    assert not watch.watcher.watching


def test_a_fill_is_never_taken_after_validity(tmp_path):
    watch = Watch(tmp_path, signal())

    watch.tick(VALID_UNTIL + timedelta(seconds=1), ask=100.0)

    assert watch.signal().state == "expired" and watch.signal().fill_price is None


def test_a_quote_seen_after_validity_does_not_fill(tmp_path, monkeypatch):
    watch = Watch(tmp_path, signal())
    watch.at(VALID_UNTIL)
    late = quote(CALL, VALID_UNTIL + timedelta(seconds=1), ask=100.0)
    monkeypatch.setattr(watch.data, "quote", lambda symbol: late)

    watch.tick()

    assert watch.signal().state == "pending"


def test_at_valid_until_a_system_filled_signal_says_the_limit_ended(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.tick()  # filled at 140.55

    watch.walk(VALID_UNTIL)
    assert watch.heads() == ["SIGNAL"]
    watch.tick(VALID_UNTIL + timedelta(seconds=1))
    watch.tick(VALID_UNTIL + timedelta(seconds=4))

    assert watch.heads() == ["SIGNAL", "LIMIT ENDED"]
    assert "cancel it" in watch.notifier.sent[1] and OWN_FILL in watch.notifier.sent[1]
    assert watch.signal().state == "filled"


def test_the_limit_ended_notice_goes_also_after_a_quick_exit(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.tick()
    watch.tick(MADE + timedelta(seconds=3), bid=90.0)  # stopped out inside the validity

    watch.tick(VALID_UNTIL + timedelta(seconds=1))

    assert watch.heads() == ["SIGNAL", "STOP", "LIMIT ENDED"]
    # After an exit alert it asks for no stop order and no sale: that could sell twice.
    notice = watch.notifier.sent[-1]
    assert "cancel it" in notice and "stop order" not in notice and "sell" not in notice.lower()


def test_an_exit_in_the_tick_the_limit_ends_gets_the_short_notice(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.tick()
    watch.walk(VALID_UNTIL)

    watch.tick(VALID_UNTIL + timedelta(seconds=1), bid=90.0)

    assert watch.heads()[-2:] == ["STOP", "LIMIT ENDED"] and "stop order" not in watch.notifier.sent[-1]


@pytest.mark.parametrize("action, price", [("took", 140.6), ("skipped", None)])
def test_no_limit_ended_notice_once_the_owner_reported(tmp_path, action, price):
    watch = Watch(tmp_path, signal())
    watch.tick()
    watch.store.add_report("20261127-0936-01", action, price, MADE + timedelta(seconds=20))

    watch.tick(VALID_UNTIL + timedelta(seconds=1))

    assert "LIMIT ENDED" not in watch.heads() and "EXPIRED" not in watch.heads()


# --- exits of the system's own fill -------------------------------------------------------------------------------


AFTER = VALID_UNTIL + timedelta(minutes=10)


@pytest.mark.parametrize("market, reason, head", [
    (dict(bid=91.35), "stop", "STOP"),
    (dict(bid=238.95), "target", "TARGET"),
    (dict(index=25620.0), "invalidated", "INDEX LEVEL"),
])
def test_a_filled_signal_exits_at_the_bid(tmp_path, market, reason, head):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), **market)

    made = watch.signal()
    assert (made.state, made.exit_reason, made.exit_price) == ("exited", reason, market.get("bid", 140.45))
    assert watch.heads()[-1] == head and OWN_FILL in watch.notifier.sent[-1]


def test_at_the_exit_time_a_filled_signal_exits_at_the_bid(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 9, 58))

    watch.tick(ist(15, 10), bid=120.0)

    made = watch.signal()
    assert (made.state, made.exit_reason, made.exit_price) == ("exited", "time", 120.0)
    assert watch.heads()[-1] == "TIME EXIT" and "Buyers are bidding 120.00 as of 15:10:00 IST" in watch.notifier.sent[-1]


def test_invalidation_wins_over_target_in_the_same_tick(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=250.0, index=25600.0)

    assert watch.signal().exit_reason == "invalidated" and watch.heads()[-1:] == ["INDEX LEVEL"]
    assert "TARGET" not in watch.heads()


def test_a_bid_of_none_never_triggers_a_stop(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=None, ask=80.0)

    assert watch.signal().state == "filled" and "STOP" not in watch.heads()


def test_without_the_index_the_stop_still_works(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=50.0, index=None)

    made = watch.signal()
    assert (made.state, made.exit_reason, made.exit_price) == ("exited", "stop", 50.0)
    assert watch.heads() == ["STOP"]


def test_without_the_index_the_target_still_works_and_the_index_level_is_not_judged(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=239.0, index=None)

    assert watch.signal().exit_reason == "target" and watch.heads() == ["TARGET"]


def test_index_lost_for_30_seconds_is_said_once_an_episode_and_its_return_too(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=45), step=3, index=None)
    assert watch.heads() == ["INDEX DATA LOST"] and watch.signal().state == "filled"
    assert "cannot be relied on" in watch.notifier.sent[0]
    watch.tick(AFTER + timedelta(seconds=48), index=25690.0)
    watch.walk(AFTER + timedelta(seconds=60), step=3)
    watch.walk(AFTER + timedelta(seconds=100), step=3, index=None)
    watch.walk(AFTER + timedelta(seconds=110), step=3, index=25700.0)

    assert watch.heads() == ["INDEX DATA LOST", "INDEX DATA BACK", "INDEX DATA LOST", "INDEX DATA BACK"]


def test_when_the_option_data_is_lost_too_only_data_lost_is_said(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=45), step=3, index=None, bid=None)

    assert watch.heads() == ["DATA LOST"]


def test_a_frozen_index_while_options_trade_counts_as_lost(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.index_moves = False
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=27), step=3)
    assert watch.heads() == []
    watch.walk(AFTER + timedelta(seconds=45), step=3)
    assert watch.heads() == ["INDEX DATA LOST"]

    watch.index_moves = True
    watch.walk(AFTER + timedelta(seconds=51), step=3)
    assert watch.heads() == ["INDEX DATA LOST", "INDEX DATA BACK"]


def test_a_still_index_while_options_do_not_trade_either_is_not_lost(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.index_moves = False
    watch.traded = AFTER - timedelta(seconds=5)
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=110), step=3)
    assert watch.heads() == []

    # Then the option's own quote is too old to act on (stale after 120 s): its data is lost, the index never is.
    watch.walk(AFTER + timedelta(minutes=3), step=3)
    assert watch.heads() == ["DATA LOST"]


def test_at_the_exit_time_without_a_bid_the_owner_is_told_and_no_price_is_invented(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 9, 58))

    watch.tick(ist(15, 10), bid=None)
    assert watch.signal().state == "filled" and watch.heads() == ["TIME EXIT"]
    assert "There is no usable price." in watch.notifier.sent[0]

    watch.tick(ist(15, 10, 3), bid=118.0)
    made = watch.signal()
    assert (made.state, made.exit_reason, made.exit_price) == ("exited", "time", 118.0)
    assert watch.heads() == ["TIME EXIT"]  # one exit alert a signal and track


def test_after_a_time_exit_alert_a_later_stop_is_recorded_without_a_second_alert(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 9, 58))

    watch.tick(ist(15, 10), bid=None)
    watch.tick(ist(15, 10, 3), bid=80.0)

    assert watch.signal().exit_reason == "stop" and watch.heads() == ["TIME EXIT"]


def test_the_owner_gets_one_exit_alert(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 141.0, AFTER)

    watch.tick(AFTER, bid=80.0)
    watch.tick(AFTER + timedelta(seconds=3), bid=250.0)

    assert watch.heads() == ["YOUR LEVELS", "STOP"]


def test_one_exit_alert_a_signal_and_track(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    for second in (3, 6, 9):
        watch.tick(AFTER + timedelta(seconds=second), bid=80.0)

    assert watch.heads() == ["STOP"]


# --- time -------------------------------------------------------------------------------------------------------


def test_at_15_00_one_warning(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(14, 59, 57))

    for moment in (ist(14, 59, 57), ist(15, 0), ist(15, 0, 3), ist(15, 0, 20)):
        watch.tick(moment)

    assert watch.heads() == ["TIME WARNING"] and OWN_FILL in watch.notifier.sent[0]


def test_at_close_a_signal_still_open_is_unscored_with_a_data_gap(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 29, 57))

    watch.tick(ist(15, 30), bid=None)

    made = watch.signal()
    assert (made.state, made.exit_reason, made.exit_price) == ("unscored", "data_gap", None)
    assert "TIME EXIT" in watch.heads() and not watch.watcher.watching


# --- lost data ----------------------------------------------------------------------------------------------------


def test_no_usable_quote_for_30_seconds_reports_data_lost_once_then_back_once(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()
    for second in range(3, 61, 3):
        watch.tick(AFTER + timedelta(seconds=second), bid=None)
        assert watch.heads().count("DATA LOST") == (1 if second >= 30 else 0)

    watch.tick(AFTER + timedelta(seconds=63), bid=140.0)
    watch.tick(AFTER + timedelta(seconds=66), bid=140.0)

    assert watch.heads() == ["DATA LOST", "DATA BACK"]


def test_every_outage_is_said_on_its_own(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=33), step=3, bid=None)
    watch.walk(AFTER + timedelta(seconds=39), step=3, bid=140.0)
    watch.walk(AFTER + timedelta(seconds=75), step=3, bid=None)
    watch.walk(AFTER + timedelta(seconds=81), step=3, bid=140.0)

    assert watch.heads() == ["DATA LOST", "DATA BACK", "DATA LOST", "DATA BACK"]


def test_every_outage_is_said_on_the_owners_track_too(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 141.0, AFTER)
    watch.tick()

    for start in (0, 40):
        watch.walk(AFTER + timedelta(seconds=start + 33), step=3, bid=None)
        watch.walk(AFTER + timedelta(seconds=start + 39), step=3, bid=140.0)

    assert watch.heads() == ["YOUR LEVELS", "DATA LOST", "DATA BACK", "DATA LOST", "DATA BACK"]


def test_a_quote_that_raises_counts_as_lost(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()
    watch.data.quotes[CALL] = DataError("quote: timeout")

    for second in range(3, 34, 3):
        watch.clock.set(AFTER + timedelta(seconds=second))
        watch.tick()

    assert watch.heads() == ["DATA LOST"] and watch.signal().state == "filled"


def test_a_gap_longer_than_30_seconds_between_ticks_reports_data_lost_then_back(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    watch.tick(AFTER + timedelta(seconds=40))

    assert watch.heads() == ["DATA LOST", "DATA BACK"]


def test_each_symbol_and_the_index_are_quoted_once_a_tick_and_one_failure_does_not_stop_the_other(tmp_path):
    watch = Watch(tmp_path, filled(), filled("20261127-0936-02", kind="baseline"),
                  put("20261127-0936-03", state="filled", fill_price=140.55), at=AFTER)
    watch.data.quotes[CALL] = DataError("quote: timeout")

    watch.tick(AFTER + timedelta(seconds=3), symbol=PUT, bid=80.0)

    assert sorted(watch.data.asked) == sorted([CALL, PUT, "index"])
    assert [watch.signal(f"20261127-0936-0{n}").state for n in (1, 2, 3)] == ["filled", "filled", "exited"]
    assert watch.heads() == ["STOP"]


# --- delivery -----------------------------------------------------------------------------------------------------


def test_failed_delivery_is_retried_and_watching_continues(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, notifier=FakeNotifier(False, False))

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    assert watch.signal().state == "exited" and not watch.watcher.alerts_ok()

    for second in range(6, 60, 3):
        watch.tick(AFTER + timedelta(seconds=second))

    assert watch.heads() == ["STOP", "STOP", "STOP"]  # two failures, then delivered
    # Not every tick: 5 seconds after the first failure, then 10 after the second.
    assert [(moment - AFTER).total_seconds() for moment in watch.notifier.sent_at] == [3, 9, 21]
    assert watch.store.alert_sent("20261127-0936-01", "system", "stop") and watch.watcher.alerts_ok()


def test_an_undelivered_alert_is_retried_after_a_restart(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, notifier=FakeNotifier(False))
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    again = Watch(tmp_path, at=AFTER + timedelta(seconds=10))
    again.watcher.tick()

    assert [_head(text) for text in again.notifier.sent] == ["STOP"]


def test_a_late_alert_says_when_it_was_made(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, notifier=FakeNotifier(False))
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    again = Watch(tmp_path, at=AFTER + timedelta(minutes=5))
    again.watcher.tick()

    assert again.notifier.sent[0].splitlines()[-1].startswith("(Sent late: made at 09:49:33 IST")


def test_a_signal_not_delivered_while_its_limit_was_valid_is_never_sent(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.notifier.answer = lambda: watch.clock() > VALID_UNTIL  # Telegram is down until the limit has ended
    watch.tick(ask=141.0)
    watch.walk(VALID_UNTIL, ask=141.0)
    tries = watch.heads().count("SIGNAL")

    for second in range(1, 120, 3):
        watch.tick(VALID_UNTIL + timedelta(seconds=second), ask=141.0)

    assert tries >= 2 and watch.heads() == ["SIGNAL"] * tries + ["EXPIRED"]
    assert not watch.store.alert_sent("20261127-0936-01", "system", "signal")
    assert any("not sent" in line and "20261127-0936-01" in line for line in watch.printed)


def test_alerts_are_ok_only_after_a_real_delivery_and_a_failure_is_pinged_until_it_works(tmp_path):
    watch = Watch(tmp_path, notifier=FakeNotifier(False, False, True))
    assert not watch.watcher.alerts_ok()

    watch.tick()
    assert watch.notifier.pings == 0  # the first alert is the first test; a ping waits a minute for it

    watch.tick(MADE + timedelta(seconds=60))  # nothing was sent: a test message, which fails
    assert watch.notifier.pings == 1 and not watch.watcher.alerts_ok()
    watch.tick(MADE + timedelta(seconds=63))
    assert watch.notifier.pings == 1  # not again before the wait

    watch.tick(MADE + timedelta(seconds=120))
    assert watch.notifier.pings == 2 and not watch.watcher.alerts_ok()
    watch.tick(MADE + timedelta(seconds=180))
    assert watch.notifier.pings == 3 and watch.watcher.alerts_ok()
    watch.tick(MADE + timedelta(seconds=400))
    assert watch.notifier.pings == 3


def test_sending_never_blocks_watching(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, background=True)
    watch.notifier.gate = threading.Event()  # every send waits until it is opened

    started = time.monotonic()
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    watch.tick(AFTER + timedelta(seconds=6))
    assert time.monotonic() - started < 1.0
    assert watch.signal().state == "exited" and watch.notifier.sent == []

    watch.notifier.gate.set()
    assert watch.watcher.close(5.0) == []
    assert watch.heads() == ["STOP"] and watch.store.alert_sent("20261127-0936-01", "system", "stop")


def test_closing_says_what_was_not_delivered(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, background=True)
    watch.notifier.gate = threading.Event()
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    left = watch.watcher.close(0.2)

    assert left == ["Not delivered: stop 20261127-0936-01 (system), made at 09:49:33 IST"]
    watch.notifier.gate.set()


# --- the owner's own trade ----------------------------------------------------------------------------------------


def test_with_no_report_alerts_say_they_follow_the_systems_own_fill(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert OWN_FILL in watch.notifier.sent[-1]


def test_after_took_the_owners_levels_are_sent_and_alerts_follow_them(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 150.0, AFTER)

    watch.tick()
    assert watch.heads() == ["YOUR LEVELS"]
    assert "Reported buy 150.00   stop 97.50   target 255.00" in watch.notifier.sent[0]

    watch.tick(AFTER + timedelta(seconds=3), bid=97.50)  # the owner's stop; the signal's is 91.35

    assert watch.heads() == ["YOUR LEVELS", "STOP"]
    assert "Stop 97.50." in watch.notifier.sent[1] and OWN_FILL not in watch.notifier.sent[1]
    assert watch.signal().state == "filled"  # the system's own record is apart


def test_the_owners_stop_is_rounded_down_to_the_tick(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 141.30, AFTER)

    watch.tick()

    # 141.30 x 0.65 = 91.845, down to 91.80; target 141.30 + 2 x 49.50 = 240.30
    assert "stop 91.80   target 240.30" in watch.notifier.sent[0]


def test_without_the_instrument_list_the_owners_levels_use_the_nifty_tick_and_time_alerts_still_go(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=ist(14, 59))
    watch.data.list_fails = True
    watch.store.add_report("20261127-0936-01", "took", 141.30, ist(14, 59))

    watch.tick()
    watch.walk(ist(15, 10), step=20)

    assert watch.heads() == ["YOUR LEVELS", "TIME WARNING", "TIME EXIT"]
    assert "stop 91.80   target 240.30" in watch.notifier.sent[0]  # on the 0.05 tick
    assert watch.data.list_asked == 1  # tried once, not on every tick


def test_the_instrument_list_is_read_once_for_the_owners_levels(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 150.0, AFTER)

    watch.walk(AFTER + timedelta(minutes=2), step=3)

    assert watch.data.list_asked == 1


def test_the_owners_trade_is_followed_when_the_system_never_filled(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 141.0, AFTER)

    watch.tick()
    watch.tick(AFTER + timedelta(seconds=3), bid=250.0)

    assert watch.heads() == ["YOUR LEVELS", "TARGET"] and watch.watcher.watching


def test_after_closed_the_owners_trade_is_no_longer_followed(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 141.0, AFTER)
    watch.tick()
    watch.store.add_report("20261127-0936-01", "closed", 150.0, AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=250.0)

    assert watch.heads() == ["YOUR LEVELS"] and not watch.watcher.watching


def test_after_skipped_no_further_alerts(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.store.add_report("20261127-0936-01", "skipped", None, AFTER)

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    watch.tick(ist(15, 10), bid=None)

    assert watch.heads() == [] and watch.signal().exit_reason == "stop"  # still tracked, silently


def test_the_owners_track_warns_and_exits_on_time(tmp_path):
    watch = Watch(tmp_path, signal(state="expired"), at=ist(14, 59))
    watch.store.add_report("20261127-0936-01", "took", 141.0, ist(14, 59))

    watch.tick()
    watch.walk(ist(15, 10), step=20)

    assert watch.heads() == ["YOUR LEVELS", "TIME WARNING", "TIME EXIT"]


# --- what is open -------------------------------------------------------------------------------------------------


def test_watching_every_15_minutes_while_anything_owner_visible_is_open(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    watch.walk(AFTER + timedelta(minutes=31), step=20)

    assert watch.heads() == ["Watching", "Watching"]
    assert "20261127-0936-01" in watch.notifier.sent[0]


def test_no_watching_message_for_silent_signals(tmp_path):
    watch = Watch(tmp_path, filled(kind="blocked"), at=AFTER)
    watch.tick()

    watch.walk(AFTER + timedelta(minutes=16), step=20)

    assert watch.heads() == [] and watch.watcher.watching


def test_restart_reloads_open_signals_and_announces_once(tmp_path):
    first = Watch(tmp_path, filled(), at=AFTER)
    first.tick()

    again = Watch(tmp_path, at=AFTER + timedelta(minutes=1))
    again.watcher.announce_restart()
    again.watcher.announce_restart()
    again.watcher.tick()
    again.tick(AFTER + timedelta(minutes=1, seconds=3), bid=80.0)

    heads = [_head(text) for text in again.notifier.sent]
    assert heads == ["Watcher restarted", "STOP"]
    assert "20261127-0936-01" in again.notifier.sent[0]


def test_a_restart_with_nothing_open_says_so(tmp_path):
    watch = Watch(tmp_path)

    watch.watcher.announce_restart()

    assert watch.notifier.sent == ["Watcher restarted. Nothing is open."]


@pytest.mark.parametrize("state, closed_as, reason, head", [
    ("pending", "expired", None, "EXPIRED"),
    ("filled", "unscored", "data_gap", "TIME EXIT"),
])
def test_a_signal_from_an_earlier_day_is_closed_on_start(tmp_path, state, closed_as, reason, head):
    yesterday = dict(created_at=ist(10, 0, day=26), valid_until=ist(10, 3, day=26), time_stop=ist(15, 10, day=26))
    made = signal("20261126-1000-01", state=state, fill_price=140.55 if state == "filled" else None, **yesterday)
    watch = Watch(tmp_path, made, filled("20261126-1000-02", kind="baseline", **yesterday), at=ist(9, 0))

    watch.watcher.announce_restart()
    watch.tick(ist(9, 0, 3))

    assert (watch.signal(made.signal_id).state, watch.signal(made.signal_id).exit_reason) == (closed_as, reason)
    assert watch.signal("20261126-1000-02").state == "unscored"
    assert watch.heads() == [head, "Watcher restarted"]
    assert watch.notifier.sent[1] == "Watcher restarted. Nothing is open."
    assert watch.store.open_signals() == []


def test_baseline_and_blocked_signals_are_tracked_silently(tmp_path):
    watch = Watch(tmp_path, signal(kind="baseline"), put(kind="blocked"))

    watch.tick()
    watch.tick(MADE + timedelta(seconds=3), symbol=PUT, bid=80.0)
    watch.tick(MADE + timedelta(seconds=40), bid=None)
    watch.tick(ist(15, 10), bid=130.0)

    assert watch.signal().state == "exited" and watch.signal().exit_reason == "time"
    assert watch.signal("20261127-0936-02").exit_reason == "stop"
    assert [text for text in watch.notifier.sent] == []


def test_a_dry_run_signal_is_watched_and_its_alerts_are_marked(tmp_path):
    watch = Watch(tmp_path, filled(dry_run=True), at=AFTER, dry_run=True)

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert watch.notifier.sent[0].startswith("DRY RUN, do not trade\nSTOP reached")


# --- one mode does not touch the other ----------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_other_modes_signals_of_today_are_neither_watched_nor_told_of(tmp_path, dry_run):
    mine = filled(dry_run=dry_run)
    other = filled("20261127-0936-02", dry_run=not dry_run)
    expired = signal("20261127-0936-03", state="expired", dry_run=not dry_run)
    watch = Watch(tmp_path, mine, other, expired, at=AFTER, dry_run=dry_run)
    watch.store.add_report("20261127-0936-03", "took", 141.0, AFTER)

    watch.watcher.announce_restart()
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    watch.walk(AFTER + timedelta(minutes=16), step=20, bid=120.0)

    assert marked_heads(watch)[:2] == ["Watcher restarted", "STOP"]
    assert not any("20261127-0936-02" in text or "20261127-0936-03" in text for text in watch.notifier.sent)
    assert watch.signal("20261127-0936-02") == other  # left exactly as it was
    assert not watch.watcher.watching


@pytest.mark.parametrize("dry_run", [True, False])
def test_only_the_other_modes_signals_open_means_nothing_to_watch(tmp_path, dry_run):
    watch = Watch(tmp_path, filled(dry_run=not dry_run), at=AFTER, dry_run=dry_run)

    watch.watcher.announce_restart()
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert [text.splitlines()[-1] for text in watch.notifier.sent] == ["Watcher restarted. Nothing is open."]
    assert not watch.watcher.watching and watch.data.asked == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_other_modes_earlier_days_are_closed_without_a_word(tmp_path, dry_run):
    yesterday = dict(created_at=ist(10, 0, day=26), valid_until=ist(10, 3, day=26), time_stop=ist(15, 10, day=26))
    pending = signal("20261126-1000-01", dry_run=not dry_run, **yesterday)
    held = filled("20261126-1000-02", dry_run=not dry_run, **yesterday)
    watch = Watch(tmp_path, pending, held, at=ist(9, 0), dry_run=dry_run)

    watch.watcher.announce_restart()
    watch.tick(ist(9, 0, 3))

    assert watch.signal("20261126-1000-01").state == "expired"
    assert watch.signal("20261126-1000-02").state == "unscored"
    assert watch.heads() == ["Watcher restarted"] and watch.store.undelivered_alerts() == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_other_modes_waiting_alerts_are_neither_sent_nor_marked_sent(tmp_path, dry_run):
    first = Watch(tmp_path, filled(dry_run=not dry_run), at=AFTER, dry_run=not dry_run,
                  notifier=FakeNotifier(answer=lambda: False))
    first.watcher.announce_restart()
    first.tick(AFTER + timedelta(seconds=3), bid=80.0)
    waiting = first.store.undelivered_alerts()
    assert len(waiting) == 2

    again = Watch(tmp_path, at=AFTER + timedelta(minutes=1), dry_run=dry_run)
    again.watcher.announce_restart()
    again.tick(AFTER + timedelta(minutes=1, seconds=3))
    left = again.watcher.close(1.0)

    assert len(again.notifier.sent) == 1 and left == []
    assert [a.id for a in again.store.undelivered_alerts()] == [a.id for a in waiting]

    back = Watch(tmp_path, at=AFTER + timedelta(minutes=2), dry_run=not dry_run)
    back.watcher.tick()

    assert marked_heads(back)[:2] == ["Watcher restarted", "STOP"] and back.store.undelivered_alerts() == []


def test_reports_written_by_another_store_on_the_same_file_are_read_each_tick(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.tick()

    SignalStore(tmp_path / "signals.db").add_report("20261127-0936-01", "skipped", None, AFTER)
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert watch.heads() == []


# --- a frozen option quote ----------------------------------------------------------------------------------------


STALE = timedelta(seconds=SETTINGS.stale_seconds)


def test_a_frozen_quote_is_no_price_no_exit_is_judged_and_data_lost_follows(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.traded = AFTER - STALE - timedelta(seconds=1)  # the option has not traded for longer than the stale time

    watch.walk(AFTER + timedelta(seconds=27), step=3, bid=50.0)  # far below the stop, but frozen
    assert watch.signal().state == "filled" and watch.heads() == []

    watch.walk(AFTER + timedelta(seconds=33), step=3, bid=50.0)
    assert watch.heads() == ["DATA LOST"] and watch.signal().state == "filled"

    watch.traded = None  # it trades again
    watch.tick(AFTER + timedelta(seconds=36), bid=50.0)
    assert watch.heads() == ["DATA LOST", "DATA BACK", "STOP"] and watch.signal().exit_reason == "stop"


@pytest.mark.parametrize("traded", [MADE - STALE - timedelta(seconds=1), "none"])
def test_a_frozen_quote_or_one_without_a_trade_time_is_not_a_fill(tmp_path, monkeypatch, traded):
    watch = Watch(tmp_path, signal())
    frozen = quote(CALL, MADE, ask=100.0, traded=traded if traded != "none" else MADE)
    if traded == "none":
        frozen = Quote(**{**frozen.__dict__, "last_trade_time": None})
    monkeypatch.setattr(watch.data, "quote", lambda symbol: frozen)

    watch.tick()

    assert watch.signal().state == "pending" and watch.heads() == ["SIGNAL"]


def test_a_quote_that_traded_within_the_stale_time_is_used(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.traded = AFTER + timedelta(seconds=3) - STALE

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert watch.signal().exit_reason == "stop"


def test_a_frozen_index_is_still_lost_when_the_options_trade_and_not_when_their_quotes_are_frozen(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER)
    watch.index_moves = False
    watch.traded = AFTER - STALE - timedelta(seconds=1)
    watch.tick()

    watch.walk(AFTER + timedelta(seconds=45), step=3)

    assert watch.heads() == ["DATA LOST"]  # the option's own price is lost; the index is not judged lost


# --- what a fill and an exit were judged on -----------------------------------------------------------------------


def test_a_system_fill_and_exit_keep_the_quote_and_index_they_were_judged_on(tmp_path):
    watch = Watch(tmp_path, signal())
    watch.tick(MADE + timedelta(seconds=3), ask=140.50)
    watch.tick(MADE + timedelta(seconds=6), bid=90.0)

    fill, out = watch.store.market_seen("20261127-0936-01")
    assert (fill.event, fill.at, fill.received_at, fill.ask, fill.bid) == (
        "fill", MADE + timedelta(seconds=3), MADE + timedelta(seconds=3), 140.50, 140.45)
    assert fill.last_trade_time == MADE + timedelta(seconds=2) and fill.index == 25690.05
    assert (out.event, out.bid, out.ask, out.received_at) == ("exit", 90.0, 140.55, MADE + timedelta(seconds=6))
    assert out.last_trade_time == MADE + timedelta(seconds=5) and out.index == 25690.0


def test_an_unscored_close_keeps_what_was_seen_and_none_for_a_missing_quote(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 29, 57))
    watch.data.quotes[CALL] = DataError("quote: timeout")

    watch.tick(ist(15, 30))

    (seen,) = watch.store.market_seen("20261127-0936-01")
    assert (seen.event, seen.received_at, seen.bid, seen.ask, seen.last_trade_time) == (
        "unscored", None, None, None, None)


def test_a_database_made_before_the_record_of_what_was_seen_still_works(tmp_path):
    import sqlite3

    SignalStore(tmp_path / "signals.db").add_signal(filled())
    with sqlite3.connect(tmp_path / "signals.db") as connection:
        connection.execute("DROP TABLE market_seen")

    watch = Watch(tmp_path, at=AFTER)
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)

    assert watch.signal().exit_reason == "stop" and len(watch.store.market_seen("20261127-0936-01")) == 1


# --- a position the owner reported, whatever the system's record says ---------------------------------------------


@pytest.mark.parametrize("state", ["pending", "filled", "exited", "expired"])
def test_a_reported_position_is_followed_in_every_system_state_also_after_a_restart(tmp_path, state):
    made = signal(state=state, fill_price=None if state in ("pending", "expired") else 140.55,
                  exit_price=90.0 if state == "exited" else None, exit_reason="stop" if state == "exited" else None)
    watch = Watch(tmp_path, made, at=AFTER)
    watch.store.add_report("20261127-0936-01", "took", 150.0, AFTER)

    watch.tick()
    assert watch.heads() == ["YOUR LEVELS"] and watch.watcher.watching

    again = Watch(tmp_path, at=AFTER + timedelta(minutes=1))
    again.watcher.announce_restart()
    again.tick(AFTER + timedelta(minutes=1, seconds=3), bid=97.5)  # the owner's stop

    assert [_head(text) for text in again.notifier.sent] == ["Watcher restarted", "STOP"]
    assert "20261127-0936-01" in again.notifier.sent[0] and "Stop 97.50." in again.notifier.sent[1]
    assert OWN_FILL not in again.notifier.sent[1]


@pytest.mark.parametrize("state", ["pending", "filled", "exited", "expired"])
def test_a_reported_position_gets_the_index_and_time_alerts_in_every_system_state(tmp_path, state):
    made = signal(state=state, fill_price=None if state in ("pending", "expired") else 140.55)
    first = Watch(tmp_path, made, at=ist(14, 59))
    first.store.add_report("20261127-0936-01", "took", 141.0, ist(14, 59))
    first.tick()

    again = Watch(tmp_path, at=ist(14, 59, 30))
    again.tick()
    again.walk(ist(15, 10), step=20)
    (tmp_path / "b").mkdir()
    index = Watch(tmp_path / "b", signal(state=state), at=AFTER)
    index.store.add_report("20261127-0936-01", "took", 141.0, AFTER)
    index.tick(AFTER + timedelta(seconds=3), index=25620.0)

    assert [_head(text) for text in first.notifier.sent] == ["YOUR LEVELS"]
    assert [_head(text) for text in again.notifier.sent] == ["TIME WARNING", "TIME EXIT"]
    assert index.heads() == ["YOUR LEVELS", "INDEX LEVEL"]


# --- alerts of an earlier day -------------------------------------------------------------------------------------


def test_an_exit_alert_not_delivered_by_the_close_is_never_sent_the_next_day(tmp_path):
    first = Watch(tmp_path, filled(), at=AFTER, notifier=FakeNotifier(answer=lambda: False))
    first.tick(AFTER + timedelta(seconds=3), bid=80.0)
    (waiting,) = first.store.undelivered_alerts()
    assert waiting.stale_after == ist(15, 30)

    again = Watch(tmp_path, at=ist(9, 20, day=28))
    again.watcher.tick()

    assert again.notifier.sent == [] and again.store.undelivered_alerts() == []
    assert any("out of date" in line and "stop 20261127-0936-01" in line for line in again.printed)


def test_an_alert_queued_before_it_had_a_stale_time_is_not_sent_on_a_later_day(tmp_path):
    from app.signals.store import Outgoing

    store = SignalStore(tmp_path / "signals.db")
    store.add_signal(filled())
    store.queue_alerts([Outgoing("20261127-0936-01", "system", "target", "TARGET reached", AFTER, False)])

    again = Watch(tmp_path, at=ist(9, 20, day=28))
    again.watcher.tick()

    assert again.notifier.sent == [] and any("out of date" in line for line in again.printed)


def test_after_the_close_an_alert_of_that_day_is_out_of_date(tmp_path):
    watch = Watch(tmp_path, filled(), at=ist(15, 29, 50), notifier=FakeNotifier(False))
    watch.tick(ist(15, 29, 53), bid=80.0)

    watch.tick(ist(15, 30, 1))

    assert watch.heads() == ["STOP"] and watch.store.undelivered_alerts() == []
    assert any("out of date" in line for line in watch.printed)


def test_alerts_held_back_behind_one_that_did_not_arrive_are_shown_on_the_console_once(tmp_path):
    watch = Watch(tmp_path, filled(), put("20261127-0936-02", state="filled", fill_price=140.55), at=AFTER,
                  notifier=FakeNotifier(answer=lambda: False))
    watch.watcher.announce_restart()  # does not arrive

    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    watch.tick(AFTER + timedelta(seconds=6), symbol=PUT, bid=80.0)
    watch.walk(AFTER + timedelta(seconds=40), step=3)

    held = [line for line in watch.printed if line.startswith("!!! NOT YET SENT")]
    assert [line.splitlines()[1].split(" ")[0] for line in held] == ["STOP", "STOP"]
    assert "20261127-0936-01" in held[0] and "20261127-0936-02" in held[1]
    assert watch.heads().count("STOP") == 0  # none overtook the restart announcement


# --- a test message that arrives ends the wait ----------------------------------------------------------------------


def test_a_test_message_that_arrived_sends_what_waits_without_the_retry_wait(tmp_path):
    watch = Watch(tmp_path, filled(), at=AFTER, notifier=FakeNotifier(False))
    watch.tick(AFTER + timedelta(seconds=3), bid=80.0)
    watch.tick(AFTER + timedelta(seconds=4))
    assert watch.heads() == ["STOP"]  # failed, and the next try waits 5 seconds

    watch.watcher.alerts_arrived()

    assert watch.heads() == ["STOP", "STOP"] and watch.store.alert_sent("20261127-0936-01", "system", "stop")
    assert watch.notifier.sent_at[-1] == AFTER + timedelta(seconds=4)
