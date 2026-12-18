"""One decision per cycle, and the dry-run ``run`` command. A person trades by hand from what these produce.

Fake market, a clock that only moves when told to, databases under ``tmp_path``. Nothing here uses the network,
reads ``backend/.env`` or builds the real dependencies.
"""

import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.markets.calendar import MarketCalendar
from app.signals import __main__ as command
from app.signals import cycle as cycle_module
from app.signals.cycle import CycleDeps, kill_is_on, loss_today, run_cycle
from app.signals.models import Candle, Contract, DataError, Quote
from app.signals.settings import load_settings
from app.signals.snapshot import load_snapshot
from app.signals.store import Signal, SignalStore
from harness.clock import ControlledClock
from harness.store import EventStore, make_session_factory
from tests.signals.fakes import FakeData

BACKEND = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(BACKEND / "config" / "signals.yaml")
IST = ZoneInfo("Asia/Kolkata")
TODAY = date(2026, 11, 27)  # a Friday
EXPIRY = date(2026, 12, 1)
INDEX = 25690.0
HOLIDAYS = {"NSE": {date(2026, 11, 24)}}
SECRET = "super-secret-token"

CALL, PUT = "NIFTY26D0125800CE", "NIFTY26D0125600PE"
CHAIN = {25600.0: {"PE": PUT}, 25800.0: {"CE": CALL}}


def ist(hour: int, minute: int, second: int = 0, day: int = 27) -> datetime:
    """A moment of November 2026 given in India time, as UTC."""
    return datetime(2026, 11, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


BREAKOUT = ist(9, 36, 30)  # the 09:30 candle has just settled
UP_REASON_START = "first 5-minute close above the opening range"


def bar(start: datetime, close: float, high: float = None, low: float = None) -> Candle:
    return Candle(start, close, close + 10 if high is None else high, close - 10 if low is None else low, close)


def candles(*closes_from_0930: float) -> list[Candle]:
    """Twenty candles of the day before, an opening range of 25620 to 25680, then one candle a close given."""
    before = [bar(ist(13, 50, day=26) + timedelta(minutes=5 * n), 25650.0) for n in range(20)]
    opening = [bar(ist(9, 15) + timedelta(minutes=5 * n), 25650.0, 25680.0, 25620.0) for n in range(3)]
    after = [bar(ist(9, 30) + timedelta(minutes=5 * n), close) for n, close in enumerate(closes_from_0930)]
    return before + opening + after


QUIET, UP, DOWN = 25660.0, 25700.0, 25580.0  # closes: inside the range, above it, below it


def quote(symbol: str, at: datetime, **changed) -> Quote:
    values = dict(symbol=symbol, last_price=140.55, bid=140.45, ask=140.55, bid_qty=650.0, ask_qty=325.0,
                  open_interest=50_000.0, volume=9_000.0, last_trade_time=at - timedelta(seconds=5), received_at=at)
    values.update(changed)
    return Quote(**values)


def live_index(at: datetime) -> float:
    """A live index moves between cycles: 25690 in even minutes, 25690.05 in odd ones. One that stays exactly the
    same while options trade is stuck."""
    return INDEX + (0.05 if at.astimezone(IST).minute % 2 else 0.0)


def market(at: datetime = BREAKOUT, closes=(UP,), cls=FakeData, **changed) -> FakeData:
    values = dict(
        contracts=[Contract(CALL, "CE", 25800.0, EXPIRY, 65, 0.05), Contract(PUT, "PE", 25600.0, EXPIRY, 65, 0.05)],
        index_price=live_index(at),
        candles=candles(*closes),
        strikes={EXPIRY: CHAIN},
        greeks={EXPIRY: {}},
        quotes={symbol: quote(symbol, at) for symbol in (CALL, PUT)},
    )
    values.update(changed)
    return cls(**values)


class Wing:
    """A cycle's dependencies on a fake market, with both databases in ``tmp_path``."""

    def __init__(self, tmp_path: Path, data: FakeData = None, at: datetime = BREAKOUT, dry_run: bool = True,
                 settings=SETTINGS) -> None:
        self.path = tmp_path
        self.clock = ControlledClock(at)
        self.data = data if data is not None else market(at)
        self.events = EventStore(make_session_factory(f"sqlite:///{(tmp_path / 'snapshots.db').as_posix()}"))
        self.store = SignalStore(tmp_path / "signals.db")
        self.kill_flag = tmp_path / "kill.flag"
        self.alerts_ok = lambda: True
        self.dry_run = dry_run
        self.settings = settings

    def deps(self) -> CycleDeps:
        return CycleDeps(data=self.data, events=self.events, store=self.store, calendar=MarketCalendar(HOLIDAYS),
                         clock=self.clock, settings=self.settings, kill_flag=self.kill_flag,
                         alerts_ok=self.alerts_ok, dry_run=self.dry_run)

    def cycle(self):
        return run_cycle(self.deps())

    def move(self, at: datetime, **changed) -> None:
        """To a later time, with a fresh market as it then is."""
        self.clock.set(at)
        self.data = market(at, **changed)

    def decisions(self, day: date = TODAY):
        return self.store.decisions(day)

    def signals(self, day: date = TODAY):
        return self.store.signals_on(day)


def stored_signal(signal_id: str, **changed) -> Signal:
    values = dict(
        signal_id=signal_id, kind="published", state="exited", dry_run=True, settings_version=SETTINGS.version,
        created_at=ist(9, 31), direction="DOWN", symbol=PUT, expiry=EXPIRY, strike=25600.0, side="BUY",
        limit=100.0, stop=65.0, target=170.0, invalidation=25800.0, valid_until=ist(9, 34),
        time_stop=ist(15, 10), lot_size=65, quantity=65, premium_total=6500.0, loss_at_stop=2275.0, delta=-0.4,
        iv=0.12, spread_pct=0.1, reasons=("earlier",),
    )
    values.update(changed)
    return Signal(**values)


# --- one decision per cycle ---------------------------------------------------------------------------------------


def closed_market(tmp_path):
    return Wing(tmp_path, at=ist(15, 30))


def data_problem(tmp_path):
    return Wing(tmp_path, market(index_price=None))


def no_breakout(tmp_path):
    return Wing(tmp_path, market(closes=(QUIET,)))


def published(tmp_path):
    return Wing(tmp_path)


def blocked(tmp_path):
    wing = Wing(tmp_path)
    wing.kill_flag.write_text("")
    return wing


@pytest.mark.parametrize("make, status, reason", [
    (closed_market, "no_trade", "market_closed"),
    (data_problem, "no_trade", "index_missing, no_quotes"),
    (no_breakout, "no_trade", "no_breakout"),
    (published, "published", UP_REASON_START),
    (blocked, "blocked", "kill_switch"),
])
def test_every_cycle_records_exactly_one_decision(tmp_path, make, status, reason):
    wing = make(tmp_path)

    decision = wing.cycle()

    (record,) = wing.decisions()
    assert decision.status == record.status == status and record.reason == decision.reason
    assert record.reason.startswith(reason) and decision.recorded
    assert record.at == decision.at == wing.clock() and record.settings_version == SETTINGS.version
    assert load_snapshot(wing.events, record.snapshot_key).taken_at == wing.clock()
    assert (decision.signal is None) == (status == "no_trade")
    assert record.signal_id == (None if decision.signal is None else decision.signal.signal_id)
    assert len(wing.signals()) == (0 if status == "no_trade" else 2)


@pytest.mark.parametrize("data, reason", [
    (lambda: market(index_price=None), "index_missing, no_quotes"),
    (lambda: market(candles=[]), "no_candles"),
    (lambda: market(quotes={}), "no_quotes"),
    (lambda: market(quotes={s: quote(s, BREAKOUT, bid=None) for s in (CALL, PUT)}), "no_quotes"),
])
def test_a_problem_with_the_whole_snapshot_publishes_nothing_and_is_named(tmp_path, data, reason):
    wing = Wing(tmp_path, data())

    decision = wing.cycle()

    assert (decision.status, decision.reason, decision.signal) == ("no_trade", reason, None)
    assert wing.signals() == []


def test_a_closed_market_publishes_nothing_even_on_a_breakout(tmp_path):
    saturday = ist(9, 36, 30, day=28)
    wing = Wing(tmp_path, market(saturday), at=saturday)

    decision = wing.cycle()

    assert decision.status == "no_trade" and "market_closed" in decision.reason
    assert wing.signals(date(2026, 11, 28)) == []


def test_one_unusable_contract_does_not_stop_the_other(tmp_path):
    data = market()
    data.quotes[PUT] = quote(PUT, BREAKOUT, last_trade_time=None)

    decision = Wing(tmp_path, data).cycle()

    assert decision.status == "published" and decision.signal.symbol == CALL


@pytest.mark.parametrize("closes, now", [
    ((UP,), ist(9, 45, 1)),  # a breakout candle that is old
    ((QUIET,), ist(10, 30)),  # a quiet one: not "no_breakout"
    ((QUIET,), ist(15, 0)),  # after the last time for a new signal
    ((), ist(9, 40, 1)),  # nothing since the opening range
])
def test_a_candle_feed_that_stopped_is_said_to_be_stale(tmp_path, closes, now):
    wing = Wing(tmp_path, market(now, closes=closes), at=now)

    assert (wing.cycle().reason, wing.signals()) == ("stale_candles", [])


DAY_BEFORE = candles()[:20]


@pytest.mark.parametrize("now, given, reason", [
    (ist(9, 45), candles(QUIET), "no_breakout"),  # ten minutes after the latest candle ended: not yet stale
    (ist(9, 20), DAY_BEFORE, "outside_entry_hours"),  # no candle of today is due yet
    (ist(9, 25), DAY_BEFORE, "outside_entry_hours"),  # ten minutes after the open
    (ist(9, 25, 1), DAY_BEFORE, "stale_candles"),  # no candle of today at all
])
def test_candles_are_not_stale_before_they_are_due(tmp_path, now, given, reason):
    wing = Wing(tmp_path, market(now, candles=given), at=now)

    assert wing.cycle().reason == reason


def test_a_reason_from_the_proposer_is_recorded(tmp_path):
    early = ist(9, 22)
    wing = Wing(tmp_path, market(early, closes=()), at=early)

    assert (wing.cycle().reason, wing.decisions()[0].reason) == ("outside_entry_hours",) * 2


@pytest.mark.parametrize("index, quoted, reason", [
    (25620.0, {}, "already_invalid"),
    (INDEX, {"open_interest": 10.0}, "no_liquid_contract"),
])
def test_a_reason_from_the_builder_is_recorded_and_the_side_may_be_tried_again(tmp_path, index, quoted, reason):
    data = market(index_price=index)
    data.quotes = {s: quote(s, BREAKOUT, **quoted) for s in data.quotes}
    wing = Wing(tmp_path, data)

    first = wing.cycle()

    assert (first.status, first.reason, wing.signals()) == ("no_trade", reason, [])
    wing.move(ist(9, 37, 30))
    assert wing.cycle().status == "published"


# --- what is stored -----------------------------------------------------------------------------------------------


def test_a_published_cycle_stores_the_signal_its_baseline_and_the_snapshot(tmp_path):
    wing = Wing(tmp_path)

    decision = wing.cycle()

    published_signal, pair = wing.signals()
    assert decision.signal == published_signal
    assert (published_signal.signal_id, pair.signal_id) == ("20261127-0936-01", "20261127-0936-02")
    assert (published_signal.kind, pair.kind) == ("published", "baseline")
    for stored in (published_signal, pair):
        assert (stored.state, stored.evidence, stored.settings_version) == ("pending", "UNPROVEN", SETTINGS.version)
        assert stored.created_at == BREAKOUT and stored.created_at.utcoffset() == timedelta(0)
        assert stored.time_stop == ist(15, 10) and stored.valid_until == BREAKOUT + timedelta(seconds=180)
        assert (stored.fill_price, stored.exit_price, stored.exit_reason) == (None, None, None)
    assert (published_signal.symbol, published_signal.limit, published_signal.stop, published_signal.target) == (
        CALL, 140.55, 91.35, 238.95)
    assert published_signal.invalidation == 25620.0
    # The pair is wrong the same distance from the index, on its own losing side.
    expected = 25620.0 if pair.direction == "UP" else 25760.0
    assert pair.invalidation == pytest.approx(expected) and pair.symbol == (CALL if pair.direction == "UP" else PUT)
    assert pair.reasons[0].startswith("baseline: random side")
    assert (published_signal.paired_with, pair.paired_with) == (None, published_signal.signal_id)
    (record,) = wing.decisions()
    assert record.signal_id == published_signal.signal_id and "baseline not built" not in record.reason
    snap = load_snapshot(wing.events, record.snapshot_key)
    assert snap.index_price == INDEX and set(snap.quotes) == {CALL, PUT}


def test_a_blocked_signal_is_stored_and_tracked_as_blocked(tmp_path):
    wing = blocked(tmp_path)

    decision = wing.cycle()

    stored, pair = wing.signals()
    assert (decision.status, decision.reason) == ("blocked", "kill_switch")
    assert decision.signal == stored and (stored.kind, stored.state) == ("blocked", "pending")
    assert pair.kind == "baseline" and pair.paired_with == stored.signal_id
    assert [s.signal_id for s in wing.store.open_signals()] == [stored.signal_id, pair.signal_id]
    assert wing.store.published_today(TODAY) == 0 and wing.store.proposed_sides(TODAY) == {"UP"}


def test_dry_run_signals_are_marked(tmp_path):
    wing = Wing(tmp_path)
    decision = wing.cycle()

    assert decision.signal.dry_run is True and [s.dry_run for s in wing.signals()] == [True, True]


def test_signals_outside_a_dry_run_are_not_marked(tmp_path):
    wing = Wing(tmp_path, dry_run=False)
    wing.cycle()

    assert [s.dry_run for s in wing.signals()] == [False, False]


def test_the_baseline_is_given_the_india_date_and_the_seed(tmp_path, monkeypatch):
    asked = []
    real = cycle_module.baseline

    def spy(proposal, index_price, day, seed):
        asked.append((proposal.direction, index_price, day, seed))
        return real(proposal, index_price, day, seed)

    monkeypatch.setattr(cycle_module, "baseline", spy)
    Wing(tmp_path).cycle()

    assert asked == [("UP", INDEX, TODAY, SETTINGS.baseline_seed)]
    assert type(asked[0][2]) is date


@pytest.mark.parametrize("make, status", [(published, "published"), (blocked, "blocked")])
def test_a_baseline_that_cannot_be_built_is_recorded_in_the_reason(tmp_path, monkeypatch, make, status):
    real = cycle_module.build

    def no_pair(snap, proposal, now, settings):
        if proposal.reason.startswith("baseline"):
            return "no_liquid_contract"
        return real(snap, proposal, now, settings)

    monkeypatch.setattr(cycle_module, "build", no_pair)
    wing = make(tmp_path)

    decision = wing.cycle()

    assert decision.status == status and decision.reason.endswith("; baseline not built: no_liquid_contract")
    assert wing.decisions()[0].reason == decision.reason
    assert [s.kind for s in wing.signals()] == [status]


def test_baselines_do_not_count_against_the_rule(tmp_path):
    wing = Wing(tmp_path, settings=replace(SETTINGS, max_signals_per_day=1))
    wing.store.add_signal(stored_signal("20261127-0931-01", kind="baseline", state="pending", direction="UP"))

    assert wing.cycle().status == "published"


# --- the risk state -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("earlier, blocked_by", [
    ({"state": "pending"}, "signal_open"),
    ({"state": "filled"}, "signal_open"),
    ({"state": "pending", "kind": "blocked"}, None),
    ({"state": "filled", "kind": "baseline"}, None),
    ({"state": "expired"}, None),
])
def test_only_an_open_published_signal_blocks_the_next(tmp_path, earlier, blocked_by):
    wing = Wing(tmp_path)
    wing.store.add_signal(stored_signal("20261127-0931-01", **earlier))

    decision = wing.cycle()

    if blocked_by is None:
        assert decision.status == "published"
    else:
        assert (decision.status, decision.reason) == ("blocked", blocked_by)


def test_a_position_the_owner_reported_blocks_until_closed(tmp_path):
    wing = Wing(tmp_path)
    wing.store.add_signal(stored_signal("20261126-1000-01", created_at=ist(10, 0, day=26), state="expired"))
    wing.store.add_report("20261126-1000-01", "took", 100.0, ist(10, 1, day=26))

    assert wing.cycle().reason == "owner_position_open"


@pytest.mark.parametrize("earlier, expected", [(2, "published"), (3, "blocked")])
def test_the_published_signals_of_today_are_counted(tmp_path, earlier, expected):
    wing = Wing(tmp_path)
    for number in range(1, earlier + 1):
        wing.store.add_signal(stored_signal(f"20261127-0931-{number:02d}"))
    wing.store.add_signal(stored_signal("20261126-0931-01", created_at=ist(9, 31, day=26)))

    decision = wing.cycle()

    assert decision.status == expected
    assert decision.signal.signal_id == f"20261127-0936-{earlier + 1:02d}"


def test_alerts_down_blocks_new_signals_when_not_dry_run(tmp_path):
    wing = Wing(tmp_path, dry_run=False)
    wing.alerts_ok = lambda: False

    decision = wing.cycle()

    assert (decision.status, decision.reason) == ("blocked", "alerts_unavailable")


def test_a_dry_run_does_not_ask_about_alerts(tmp_path):
    wing = Wing(tmp_path)

    def never():
        raise AssertionError("a dry run sends no alerts")

    wing.alerts_ok = never

    assert wing.cycle().status == "published"


def test_restart_does_not_propose_the_same_side_again(tmp_path):
    first = Wing(tmp_path)
    assert first.cycle().status == "published"

    restarted = Wing(tmp_path, at=ist(9, 37, 30))  # new store objects on the same files
    decision = restarted.cycle()

    assert (decision.status, decision.reason) == ("no_trade", "already_proposed")
    assert len(restarted.signals()) == 2 and len(restarted.decisions()) == 2


def test_after_a_restart_the_other_side_may_be_proposed_with_a_new_id(tmp_path):
    Wing(tmp_path).cycle()
    later = ist(9, 41, 30)

    decision = Wing(tmp_path, market(later, closes=(UP, DOWN), index_price=25600.0), at=later).cycle()

    # Blocked: nothing follows the first signal yet, so it is still open.
    assert (decision.status, decision.reason) == ("blocked", "signal_open")
    assert decision.signal.direction == "DOWN" and decision.signal.signal_id == "20261127-0941-03"


# --- one mode does not touch the other ----------------------------------------------------------------------------


def records_that_would_block(wing, dry_run: bool) -> None:
    """Of one mode: an open signal, three published today with a heavy loss, a side proposed, a position held."""
    wing.store.add_signal(stored_signal("20261127-0931-01", state="pending", direction="UP", dry_run=dry_run))
    for number in (2, 3):
        wing.store.add_signal(closed(number, 10_000.0, 1.0, dry_run=dry_run))
    wing.store.add_report("20261127-0931-02", "took", 100.0, ist(9, 32))


@pytest.mark.parametrize("dry_run", [True, False])
def test_records_of_the_other_mode_never_block_or_limit(tmp_path, dry_run):
    wing = Wing(tmp_path, dry_run=dry_run, settings=replace(SETTINGS, daily_loss_stop=20_000.0))
    records_that_would_block(wing, not dry_run)

    assert wing.cycle().status == "published"


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("earlier, reason", [
    ({"state": "filled"}, "signal_open"),
    ({"state": "exited", "fill_price": 10_000.0, "exit_price": 1.0}, "daily_loss_stop"),
])
def test_records_of_the_same_mode_do_block(tmp_path, dry_run, earlier, reason):
    wing = Wing(tmp_path, dry_run=dry_run, settings=replace(SETTINGS, daily_loss_stop=20_000.0))
    wing.store.add_signal(stored_signal("20261127-0931-01", dry_run=dry_run, **earlier))

    assert wing.cycle().reason == reason


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_side_proposed_in_the_same_mode_is_not_proposed_again(tmp_path, dry_run):
    wing = Wing(tmp_path, dry_run=dry_run)
    wing.store.add_signal(stored_signal("20261127-0931-01", direction="UP", dry_run=dry_run))

    assert wing.cycle().reason == "already_proposed"


# --- the alert channel in hand trading ----------------------------------------------------------------------------


def test_the_alert_channel_is_asked_only_for_a_signal_that_would_be_published(tmp_path):
    wing = Wing(tmp_path, dry_run=False)
    asked = []
    wing.alerts_ok = lambda: asked.append(len(wing.signals())) or True
    wing.kill_flag.write_text("")
    assert wing.cycle().reason == "kill_switch" and asked == []

    wing.kill_flag.unlink()
    wing.move(ist(9, 41, 30), closes=(UP, DOWN), index_price=25600.0)
    assert wing.cycle().status == "published"
    assert asked == [2]  # once, before the new signal was stored


@pytest.mark.parametrize("meanwhile, reason", [
    (lambda wing: wing.kill_flag.write_text(""), "kill_switch"),
    (lambda wing: wing.store.add_signal(stored_signal("20261127-0931-01", state="filled", dry_run=False)),
     "signal_open"),
])
def test_what_changes_while_the_alert_channel_is_asked_still_blocks(tmp_path, meanwhile, reason):
    wing = Wing(tmp_path, dry_run=False)  # a test message can take half a minute
    wing.alerts_ok = lambda: meanwhile(wing) is None or True

    decision = wing.cycle()

    assert (decision.status, decision.reason) == ("blocked", reason)


def test_an_alert_check_that_raises_publishes_nothing(tmp_path):
    wing = Wing(tmp_path, dry_run=False)
    wing.alerts_ok = raising(RuntimeError(SECRET))

    decision = wing.cycle()

    assert (decision.status, decision.reason) == ("no_trade", "cycle_failed: RuntimeError")
    assert wing.signals() == []


# --- the day's loss -----------------------------------------------------------------------------------------------


def with_signals(tmp_path, *signals) -> SignalStore:
    store = SignalStore(tmp_path / "signals.db")
    for made in signals:
        store.add_signal(made)
    return store


def closed(number: int, fill: float, exit_: float, **changed) -> Signal:
    return stored_signal(f"20261127-0931-{number:02d}", fill_price=fill, exit_price=exit_, **changed)


def test_no_closed_signal_means_no_loss(tmp_path):
    store = with_signals(tmp_path, stored_signal("20261127-0931-01", state="filled", fill_price=100.0),
                         stored_signal("20261127-0931-02", state="pending"),
                         stored_signal("20261127-0931-03", state="expired"))

    assert loss_today(store, TODAY) == 0.0


def test_wins_are_taken_off_the_losses(tmp_path):
    store = with_signals(tmp_path, closed(1, 100.0, 60.0), closed(2, 100.0, 110.0))

    assert loss_today(store, TODAY) == 1950.0  # 40 * 65 lost, 10 * 65 won


def test_a_winning_day_is_no_loss(tmp_path):
    store = with_signals(tmp_path, closed(1, 100.0, 90.0), closed(2, 100.0, 170.0))

    assert loss_today(store, TODAY) == 0.0


def test_only_todays_published_signals_count(tmp_path):
    store = with_signals(
        tmp_path, closed(1, 100.0, 90.0), closed(2, 100.0, 1.0, kind="blocked"),
        closed(3, 100.0, 1.0, kind="baseline"),
        stored_signal("20261126-0931-01", created_at=ist(9, 31, day=26), fill_price=100.0, exit_price=1.0),
    )

    assert loss_today(store, TODAY) == 650.0


def test_the_owners_prices_are_used_when_both_are_reported(tmp_path):
    store = with_signals(tmp_path, closed(1, 100.0, 90.0))
    store.add_report("20261127-0931-01", "took", 102.0, ist(9, 32))
    assert loss_today(store, TODAY) == 650.0  # an entry alone: the system's prices

    store.add_report("20261127-0931-01", "closed", 82.0, ist(9, 50))
    assert loss_today(store, TODAY) == 1300.0


def test_a_trade_the_owner_closed_counts_though_the_system_never_filled(tmp_path):
    store = with_signals(tmp_path, stored_signal("20261127-0931-01", state="expired"))
    store.add_report("20261127-0931-01", "took", 100.0, ist(9, 32))
    store.add_report("20261127-0931-01", "closed", 95.0, ist(9, 50))

    assert loss_today(store, TODAY) == 325.0


def test_a_filled_signal_that_ended_unscored_counts_its_full_premium(tmp_path):
    store = with_signals(
        tmp_path, stored_signal("20261127-0931-01", state="unscored", fill_price=100.0),
        closed(2, 100.0, 110.0),  # 650 won
        stored_signal("20261127-0931-03", state="unscored", fill_price=100.0, kind="blocked"),
        stored_signal("20261127-0931-04", state="unscored", fill_price=100.0, kind="baseline"),
    )

    assert loss_today(store, TODAY) == 5850.0  # the premium of 6500, less the win


def test_the_owners_prices_settle_an_unscored_signal(tmp_path):
    store = with_signals(tmp_path, stored_signal("20261127-0931-01", state="unscored", fill_price=100.0))
    store.add_report("20261127-0931-01", "took", 100.0, ist(9, 32))
    assert loss_today(store, TODAY) == 6500.0  # taken and not reported closed: still the full premium

    store.add_report("20261127-0931-01", "closed", 90.0, ist(9, 50))
    assert loss_today(store, TODAY) == 650.0


@pytest.mark.parametrize("state, prices", [
    ("exited", {"fill_price": 100.0, "exit_price": 1.0}),
    ("unscored", {"fill_price": 100.0}),
])
def test_a_signal_the_owner_skipped_counts_nothing(tmp_path, state, prices):
    store = with_signals(tmp_path, stored_signal("20261127-0931-01", state=state, **prices))
    store.add_report("20261127-0931-01", "skipped", None, ist(9, 32))

    assert loss_today(store, TODAY) == 0.0


def test_the_loss_can_be_asked_for_one_mode(tmp_path):
    store = with_signals(tmp_path, closed(1, 100.0, 90.0), closed(2, 100.0, 80.0, dry_run=False))

    assert (loss_today(store, TODAY, True), loss_today(store, TODAY, False)) == (650.0, 1300.0)


def test_the_loss_is_exact_to_the_paisa(tmp_path):
    # In binary floating point (140.55 - 91.35) * 65 is 3198.0000000000005, and three of them drift further.
    store = with_signals(tmp_path, *(closed(number, 140.55, 91.35) for number in (1, 2, 3)))

    assert loss_today(store, TODAY) == 9594.0


def test_the_days_loss_blocks_the_next_signal(tmp_path):
    wing = Wing(tmp_path, settings=replace(SETTINGS, daily_loss_stop=12_000.0))
    wing.store.add_signal(closed(1, 140.0, 90.0))  # 3250 lost; with the premium of 9135.75 that passes 12000

    assert wing.cycle().reason == "daily_loss_stop"


# --- the kill flag ------------------------------------------------------------------------------------------------


def test_the_kill_flag_is_off_only_when_it_is_not_there(tmp_path):
    flag = tmp_path / "kill.flag"
    assert kill_is_on(flag) is False
    assert kill_is_on(tmp_path / "no" / "folder" / "kill.flag") is False

    flag.write_text("")
    assert kill_is_on(flag) is True
    flag.unlink()
    flag.mkdir()
    assert kill_is_on(flag) is True


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("broken disk")])
def test_a_kill_flag_that_cannot_be_looked_at_is_on(tmp_path, monkeypatch, error):
    def refuse(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(Path, "lstat", refuse)

    assert kill_is_on(tmp_path / "kill.flag") is True


# --- when something raises ----------------------------------------------------------------------------------------


def raising(error):
    def fail(*args, **kwargs):
        raise error

    return fail


FAILURES = {
    "instrument list": lambda wing, patch, error: patch.setattr(wing.data, "contracts", raising(error)),
    "index price": lambda wing, patch, error: patch.setattr(wing.data, "index_price", raising(error)),
    "quote": lambda wing, patch, error: patch.setattr(wing.data, "quote", raising(error)),
    "snapshot store": lambda wing, patch, error: patch.setattr(wing.events, "add", raising(error)),
    "data check": lambda wing, patch, error: patch.setattr(cycle_module, "data_problems", raising(error)),
    "proposed sides": lambda wing, patch, error: patch.setattr(wing.store, "proposed_sides", raising(error)),
    "proposer": lambda wing, patch, error: patch.setattr(cycle_module, "propose", raising(error)),
    "builder": lambda wing, patch, error: patch.setattr(cycle_module, "build", raising(error)),
    "risk state": lambda wing, patch, error: patch.setattr(wing.store, "published_today", raising(error)),
    "risk check": lambda wing, patch, error: patch.setattr(cycle_module, "block_reason", raising(error)),
    "baseline": lambda wing, patch, error: patch.setattr(cycle_module, "baseline", raising(error)),
    "signal ids": lambda wing, patch, error: patch.setattr(wing.store, "new_signal_ids", raising(error)),
}


@pytest.mark.parametrize("where", FAILURES)
def test_an_exception_anywhere_records_no_trade_with_its_type_and_no_secret(tmp_path, monkeypatch, capsys, where):
    wing = Wing(tmp_path)
    FAILURES[where](wing, monkeypatch, RuntimeError(f"token={SECRET}"))

    decision = wing.cycle()

    (record,) = wing.decisions()
    assert (decision.status, decision.reason, decision.signal) == ("no_trade", "cycle_failed: RuntimeError", None)
    assert (record.status, record.reason, record.signal_id) == ("no_trade", "cycle_failed: RuntimeError", None)
    assert wing.signals() == [] and record.at == BREAKOUT
    stored = "".join(path.read_bytes().decode("latin-1") for path in tmp_path.glob("signals.db*"))
    assert SECRET not in capsys.readouterr().out + stored


@pytest.mark.parametrize("where", ["snapshot store", "builder"])
def test_the_snapshot_key_is_recorded_only_for_a_snapshot_that_was_saved(tmp_path, monkeypatch, where):
    wing = Wing(tmp_path)
    FAILURES[where](wing, monkeypatch, OSError("disk"))

    wing.cycle()

    (record,) = wing.decisions()
    assert record.snapshot_key == (None if where == "snapshot store" else BREAKOUT.isoformat())


def test_the_text_of_a_data_error_is_recorded_on_one_line(tmp_path, monkeypatch):
    wing = Wing(tmp_path)
    monkeypatch.setattr(wing.data, "contracts", raising(DataError("instrument list:\n  Timeout")))

    assert wing.cycle().reason == "cycle_failed: DataError: instrument list: Timeout"


def test_an_interrupt_is_not_swallowed(tmp_path, monkeypatch):
    wing = Wing(tmp_path)
    monkeypatch.setattr(wing.data, "contracts", raising(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        wing.cycle()


def test_a_signal_that_cannot_be_stored_is_not_published(tmp_path, monkeypatch):
    wing = Wing(tmp_path)
    # The baseline's id is already taken, so the cycle's own transaction fails as a whole.
    wing.store.add_signal(stored_signal("20261127-0936-02", created_at=ist(9, 36, day=26), kind="baseline"))
    monkeypatch.setattr(wing.store, "new_signal_ids", lambda at, count: ["20261127-0936-01", "20261127-0936-02"])

    decision = wing.cycle()

    (record,) = wing.decisions()
    assert (decision.status, decision.signal, decision.recorded) == ("no_trade", None, True)
    assert decision.reason == record.reason == "cycle_failed: IntegrityError"
    assert wing.store.signal("20261127-0936-01") is None and wing.signals() == []


@pytest.mark.parametrize("make", [published, no_breakout])
def test_a_decision_that_cannot_be_stored_publishes_nothing(tmp_path, monkeypatch, make):
    wing = make(tmp_path)
    monkeypatch.setattr(wing.store, "add_decision", raising(OSError(f"disk full {SECRET}")))

    decision = wing.cycle()

    assert (decision.status, decision.signal, decision.recorded) == ("no_trade", None, False)
    assert decision.reason == "decision not stored: OSError" and decision.at == BREAKOUT
    assert wing.decisions() == [] and wing.signals() == []


# --- replay -------------------------------------------------------------------------------------------------------


def replayed(snap) -> FakeData:
    """The market as the snapshot saw it."""
    chain = {}
    for contract in snap.contracts:
        chain.setdefault(contract.strike, {})[contract.kind] = contract.symbol
    return FakeData(contracts=snap.contracts, index_price=snap.index_price, candles=snap.candles,
                    strikes={snap.expiry: chain}, greeks={snap.expiry: snap.greeks}, quotes=snap.quotes)


def seen(decision):
    made = decision.signal
    prices = None if made is None else (made.symbol, made.limit, made.stop, made.target, made.invalidation)
    return decision.status, decision.reason, prices


def test_replaying_stored_snapshots_gives_the_same_decisions(tmp_path):
    class Slow(FakeData):
        clock = None

        def quote(self, symbol):
            self.clock.advance(timedelta(seconds=2))
            return super().quote(symbol)

    (tmp_path / "live").mkdir()
    (tmp_path / "replay").mkdir()
    live = Wing(tmp_path / "live", at=ist(9, 21))
    moments = [  # at 09:37:30 the index has not moved since 09:36:30 while the options traded: it is stuck
        (ist(9, 21), (), live_index(ist(9, 21))), (ist(9, 31, 30), (), live_index(ist(9, 31))),
        (BREAKOUT, (UP,), live_index(BREAKOUT)), (ist(9, 37, 30), (UP,), live_index(BREAKOUT)),
        (ist(9, 41, 30), (UP, DOWN), 25600.0), (ist(9, 55), (UP, DOWN), INDEX),
    ]
    first = []
    for at, closes, index in moments:
        live.move(at, closes=closes, cls=Slow, index_price=index)
        live.data.clock = live.clock
        first.append(live.cycle())

    again = Wing(tmp_path / "replay", at=ist(9, 0))
    second = []
    for record in live.decisions():
        snap = load_snapshot(live.events, record.snapshot_key)
        again.clock.set(snap.taken_at)
        again.data = replayed(snap)
        second.append(again.cycle())

    assert [seen(d) for d in second] == [seen(d) for d in first]
    assert [d.at for d in second] == [d.at for d in first]
    assert [d.status for d in first] == ["no_trade", "no_trade", "published", "no_trade", "blocked", "no_trade"]
    assert first[3].reason == second[3].reason == "index_frozen"
    assert first[2].at == BREAKOUT + timedelta(seconds=4)  # the snapshot was taken once both quotes were in


# --- a stuck index ------------------------------------------------------------------------------------------------


def two_cycles(tmp_path, second_index, second_traded=None, second_at=ist(9, 37, 30)):
    """A cycle at 09:36:30 (a breakout, published), then one at ``second_at`` with the index and trade time given."""
    wing = Wing(tmp_path)
    wing.cycle()
    wing.move(second_at, closes=(UP, DOWN), index_price=second_index)
    if second_traded is not None:
        wing.data.quotes = {s: quote(s, second_at, last_trade_time=second_traded) for s in (CALL, PUT)}
    return wing


def test_an_index_unchanged_while_options_traded_publishes_nothing(tmp_path):
    wing = two_cycles(tmp_path, INDEX)

    decision = wing.cycle()

    assert (decision.status, decision.reason, decision.signal) == ("no_trade", "index_frozen", None)
    assert len(wing.signals()) == 2  # only the first cycle's


def test_an_index_unchanged_while_options_did_not_trade_either_is_a_quiet_market(tmp_path):
    wing = two_cycles(tmp_path, INDEX, second_traded=BREAKOUT - timedelta(seconds=5))  # as in the first snapshot

    assert wing.cycle().reason != "index_frozen"


def test_an_index_that_moved_is_not_frozen(tmp_path):
    wing = two_cycles(tmp_path, INDEX + 0.05)

    assert wing.cycle().reason != "index_frozen"


def test_a_snapshot_of_an_earlier_day_is_not_compared(tmp_path):
    yesterday = ist(15, 29, day=26)
    wing = Wing(tmp_path, market(yesterday, closes=(), index_price=INDEX), at=yesterday)
    wing.cycle()
    wing.move(BREAKOUT, index_price=INDEX)

    assert wing.cycle().status == "published"


def test_a_replay_of_a_stuck_index_decides_the_same(tmp_path):
    (tmp_path / "live").mkdir()
    (tmp_path / "replay").mkdir()
    live = two_cycles(tmp_path / "live", INDEX)
    live.cycle()
    again = Wing(tmp_path / "replay")

    decisions = []
    for record in live.decisions():
        snap = load_snapshot(live.events, record.snapshot_key)
        again.clock.set(snap.taken_at)
        again.data = replayed(snap)
        decisions.append(again.cycle().reason)

    assert decisions == [record.reason for record in live.decisions()] and decisions[1] == "index_frozen"


# --- the run command ----------------------------------------------------------------------------------------------


class Dry:
    """``run`` on a fake market, with a clock that moves only while the command sleeps."""

    def __init__(self, tmp_path: Path, start: datetime, data_at=None, holidays=None, background=False) -> None:
        self.wing = Wing(tmp_path, at=start)
        self.background = background
        self.clock = self.wing.clock
        self.data_at = data_at or (lambda now: market(now))
        self.holidays = HOLIDAYS if holidays is None else holidays
        self.slept = []
        self.wing.data = self.data_at(start)

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0 and len(self.slept) < 1000
        self.slept.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))
        fresh = self.data_at(self.clock())
        self.wing.data.__dict__.update(fresh.__dict__)

    def deps(self) -> command.Deps:
        return command.Deps(
            settings=self.wing.settings, data=self.wing.data, events=self.wing.events, holidays=self.holidays,
            holidays_path=self.wing.path / "market_holidays.yaml", clock=self.clock, sleep=self.sleep,
            store=self.wing.store, kill_flag=self.wing.kill_flag, run_lock=self.wing.path / "run.lock",
            alerts_in_background=self.background)

    def run(self) -> int:
        return command.main(["run"], deps_factory=self.deps)


def quiet(now):
    return market(now, closes=(QUIET,))


RESTARTED = [  # how every dry run begins
    "=== DRY RUN, do not trade ===",
    "Signals and alerts are only printed here. Nothing is sent to your phone.",
    "DRY RUN, do not trade",
    "Watcher restarted. Nothing is open.",
]


def interrupt(seconds):
    raise KeyboardInterrupt


def test_run_prints_a_published_signal_in_full(tmp_path, capsys):
    dry = Dry(tmp_path, ist(9, 36, 30))
    dry.sleep = interrupt  # after the first cycle

    assert dry.run() == 130

    assert capsys.readouterr().out.splitlines() == RESTARTED + [
        "DRY RUN, do not trade",
        "SIGNAL 20261127-0936-01  published 09:36:30 IST  valid until 09:39:30 IST   evidence: UNPROVEN",
        "NIFTY 01-Dec 25800 CE   BUY 1 lot (65)   limit 140.55   stop 91.35   target 238.95",
        "Symbol NIFTY26D0125800CE",
        "Full premium 9135.75 + costs   Loss at stop 3198.00 + costs   Exit by 15:10 IST   Wrong if NIFTY < 25620",
        "Stopped.",
    ]
    assert [s.dry_run for s in dry.wing.signals()] == [True, True]  # the baseline is stored and not printed


def test_run_prints_a_blocked_signal_and_says_not_to_buy(tmp_path, capsys):
    start = ist(9, 41, 30)
    dry = Dry(tmp_path, start, lambda now: market(now, closes=(QUIET, DOWN), index_price=25600.5))
    dry.wing.kill_flag.write_text("")
    dry.sleep = interrupt

    assert dry.run() == 130

    lines = capsys.readouterr().out.splitlines()
    assert "Kill switch is on: no new signal will be published until: python -m app.signals resume" in lines
    lines = lines[lines.index(RESTARTED[-1]) + 1:]
    assert lines[:2] == [
        "DRY RUN, do not trade",
        "SIGNAL 20261127-0941-01  blocked 09:41:30 IST  valid until 09:44:30 IST   evidence: UNPROVEN",
    ]
    assert lines[2].startswith("NIFTY 01-Dec 25600 PE   BUY 1 lot (65)   limit 140.55")
    assert lines[3] == "Symbol NIFTY26D0125600PE"
    assert lines[4].endswith("Wrong if NIFTY > 25680")
    assert lines[5:] == ["Blocked, do not buy: kill_switch", "Stopped."]


def test_identical_no_trade_lines_are_printed_once(tmp_path, capsys):
    def data_at(now):
        data = market(now, closes=(QUIET,))
        data.candle_list += [bar(ist(9, 35) + timedelta(minutes=5 * n), QUIET) for n in range(80)]
        if ist(15, 26) <= now < ist(15, 28):
            data.index = None
        return data

    dry = Dry(tmp_path, ist(15, 23), data_at)

    assert dry.run() == 0

    shown = capsys.readouterr().out.splitlines()
    expected = RESTARTED + [
        "15:23:00  no trade: outside_entry_hours",
        # Why data is missing is shown with the reason, without opening the database.
        "15:26:00  no trade: index_missing, no_quotes  (first error: index price: none given)",
        "15:28:00  no trade: outside_entry_hours",
        "NSE is closed for 2026-11-27: the dry run has ended.",
    ]
    assert shown[:len(expected)] == expected
    assert shown[len(expected)].startswith("Signal report 2026-11-27")  # after the close the day's report follows
    assert len(dry.wing.decisions()) == 7  # every cycle recorded, from 15:23 to 15:29


def test_a_signal_between_two_equal_no_trade_lines_lets_both_show(tmp_path, capsys):
    dry = Dry(tmp_path, ist(9, 36, 30))
    outcomes = ["no_trade", "no_trade", "published", "no_trade", "stop"]  # one a cycle

    def data_at(now):
        step = outcomes[int((now - ist(9, 36, 30)).total_seconds() // 60)]
        if step == "stop":
            raise KeyboardInterrupt
        return market(now, closes=(UP,)) if step == "published" else market(now, quotes={})

    dry.wing.data = data_at(dry.clock())
    dry.data_at = data_at

    assert dry.run() == 130

    lines = capsys.readouterr().out.splitlines()
    no_quotes = "no trade: no_quotes  (first error: NIFTY26D0125600PE: quote NIFTY26D0125600PE: none given)"
    assert [line for line in lines if "no trade" in line] == [f"09:36:30  {no_quotes}", f"09:39:30  {no_quotes}"]
    assert sum(line.startswith("SIGNAL") for line in lines) == 1


def test_every_decision_that_cannot_be_stored_is_one_line_and_run_goes_on(tmp_path, monkeypatch, capsys):
    dry = Dry(tmp_path, ist(15, 28), quiet)
    monkeypatch.setattr(dry.wing.store, "add_decision", raising(OSError(SECRET)))

    assert dry.run() == 0

    lines = capsys.readouterr().out.splitlines()[len(RESTARTED):]
    assert lines[:2] == [
        "15:28:00  no trade: decision not stored: OSError",
        "15:29:00  no trade: decision not stored: OSError",
    ]
    assert len(lines) == 3 and SECRET not in "".join(lines)


def test_a_line_that_cannot_be_made_does_not_stop_run(tmp_path, monkeypatch, capsys):
    dry = Dry(tmp_path, ist(15, 28), quiet)
    monkeypatch.setattr(command, "run_cycle", raising(RuntimeError(SECRET)))

    assert dry.run() == 0

    lines = capsys.readouterr().out.splitlines()[len(RESTARTED):]
    assert lines[:2] == ["15:28:00  cycle failed: RuntimeError", "15:29:00  cycle failed: RuntimeError"]
    assert SECRET not in "".join(lines)


def test_run_waits_for_the_open_and_decides_once_a_cycle(tmp_path, capsys):
    dry = Dry(tmp_path, ist(9, 12, 30), lambda now: market(now, closes=()))

    def until_nine_seventeen(seconds):
        if dry.clock() >= ist(9, 16):
            raise KeyboardInterrupt
        Dry.sleep(dry, seconds)

    dry.sleep = until_nine_seventeen

    assert dry.run() == 130

    assert dry.slept == [60.0, 60.0, 30.0, 60.0]
    assert [record.at for record in dry.wing.decisions()] == [ist(9, 15), ist(9, 16)]
    lines = capsys.readouterr().out.splitlines()[len(RESTARTED):]
    assert lines[0] == "Waiting for the market to open at 09:15 IST."
    assert lines[1] == "09:15:00  no trade: outside_entry_hours" and len(lines) == 3


def test_run_watches_an_open_signal_every_few_seconds_between_cycles_and_prints_its_alerts(tmp_path, capsys):
    start = ist(9, 36, 30)

    def data_at(now):
        data = market(now)
        if now >= start + timedelta(seconds=9):  # the call falls to its stop
            data.quotes[CALL] = quote(CALL, now, bid=91.0)
        return data

    dry = Dry(tmp_path, start, data_at)

    def until_nine_thirty_eight(seconds):
        if dry.clock() >= ist(9, 38):
            raise KeyboardInterrupt
        Dry.sleep(dry, seconds)

    dry.sleep = until_nine_thirty_eight

    assert dry.run() == 130

    assert dry.slept[:3] == [3.0, 3.0, 3.0]  # filled, then watched every 3 s (the baseline too, silently)
    out = capsys.readouterr().out
    assert out.count("SIGNAL 20261127-0936-01") == 1
    assert "STOP reached 20261127-0936-01: NIFTY26D0125800CE" in out
    assert "Buyers are bidding 91.00 as of 09:36:39 IST. Stop 91.35." in out
    (made, pair) = dry.wing.signals()
    assert (made.state, made.exit_reason, made.exit_price) == ("exited", "stop", 91.0)
    assert pair.paired_with == made.signal_id


@pytest.mark.parametrize("command_name", ["run", "record"])
def test_a_clock_set_back_never_makes_the_wait_between_cycles_longer_than_a_cycle(tmp_path, monkeypatch, command_name):
    dry = Dry(tmp_path, ist(15, 27), quiet)
    real, back = dry.clock, []
    dry.clock = lambda: real() - (timedelta(hours=1) if back else timedelta(0))

    def take_and_set_back(*args, **kwargs):
        back.append(True)  # the computer's clock is corrected by an hour during the first cycle
        raise DataError("no data")

    monkeypatch.setattr(command, "take_snapshot", take_and_set_back)
    monkeypatch.setattr(cycle_module, "take_snapshot", take_and_set_back)

    def sleep(seconds):
        dry.slept.append(seconds)
        if len(dry.slept) >= 5:
            raise KeyboardInterrupt
        real.advance(timedelta(seconds=seconds))

    dry.sleep = sleep

    assert command.main([command_name], deps_factory=dry.deps) == 130

    assert dry.slept and max(dry.slept) <= SETTINGS.cycle_seconds


def test_the_first_error_shown_with_a_no_trade_is_one_line_of_about_200_characters(tmp_path, capsys):
    long_error = "index price: " + "word\n" * 100

    def data_at(now):
        data = market(now, closes=(QUIET,))
        data.index_price = raising(DataError(long_error))
        return data

    dry = Dry(tmp_path, ist(15, 29), data_at)

    assert dry.run() == 0

    (line,) = [line for line in capsys.readouterr().out.splitlines() if "no trade" in line]
    shown = line.split("(first error: ", 1)[1]
    assert line.startswith("15:29:00  no trade: index_missing, no_quotes  (first error: index price: word word")
    assert len(shown) == 201 and shown.endswith(")")


def test_a_watcher_failure_is_one_line_and_watching_goes_on(tmp_path, monkeypatch, capsys):
    from app.signals.watcher import Watcher

    dry = Dry(tmp_path, ist(15, 28), quiet)
    monkeypatch.setattr(Watcher, "tick", raising(RuntimeError(SECRET)))

    assert dry.run() == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines.count("15:28:00  watch failed: RuntimeError") == 1
    assert lines.count("15:29:00  watch failed: RuntimeError") == 1
    assert SECRET not in "\n".join(lines)


def test_at_the_close_a_signal_still_open_is_unscored(tmp_path, capsys):
    dry = Dry(tmp_path, ist(15, 29), lambda now: market(now, closes=(QUIET,), quotes={}))
    dry.wing.store.add_signal(stored_signal("20261127-0931-01", state="filled", fill_price=100.0, kind="baseline"))

    assert dry.run() == 0

    assert dry.wing.store.signal("20261127-0931-01").state == "unscored"
    assert dry.wing.store.open_signals() == []


def test_a_signal_from_an_earlier_day_is_closed_when_run_starts(tmp_path, capsys):
    dry = Dry(tmp_path, ist(9, 0), quiet)
    dry.wing.store.add_signal(stored_signal("20261126-0931-01", state="pending", created_at=ist(9, 31, day=26),
                                            valid_until=ist(9, 34, day=26), time_stop=ist(15, 10, day=26)))
    dry.sleep = interrupt

    assert dry.run() == 130

    assert dry.wing.store.signal("20261126-0931-01").state == "expired"
    out = capsys.readouterr().out
    assert out.index("EXPIRED 20261126-0931-01") < out.index("Watcher restarted. Nothing is open.")


def test_run_with_alerts_sent_in_the_background_prints_the_same_before_it_stops(tmp_path, capsys):
    dry = Dry(tmp_path, ist(9, 36, 30), background=True)
    dry.sleep = interrupt

    assert dry.run() == 130

    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "Stopped."
    assert sorted(lines[:-1]) == sorted(RESTARTED + [
        "DRY RUN, do not trade",
        "SIGNAL 20261127-0936-01  published 09:36:30 IST  valid until 09:39:30 IST   evidence: UNPROVEN",
        "NIFTY 01-Dec 25800 CE   BUY 1 lot (65)   limit 140.55   stop 91.35   target 238.95",
        "Symbol NIFTY26D0125800CE",
        "Full premium 9135.75 + costs   Loss at stop 3198.00 + costs   Exit by 15:10 IST   Wrong if NIFTY < 25620",
    ])


@pytest.mark.parametrize("start", [ist(10, 0, day=28), ist(8, 0, day=24), ist(15, 30)])
def test_run_stops_when_there_is_nothing_to_decide(tmp_path, capsys, start):
    dry = Dry(tmp_path, start)

    assert dry.run() == 0

    assert len(capsys.readouterr().out.splitlines()) == len(RESTARTED) + 1 and dry.slept == []


def test_run_refuses_without_the_years_holidays(tmp_path, capsys):
    dry = Dry(tmp_path, ist(10, 0), holidays={})

    assert dry.run() == 2

    assert "2026" in capsys.readouterr().out and dry.slept == []


# --- where things are ---------------------------------------------------------------------------------------------


def test_the_database_and_the_kill_flag_are_found_from_the_package(real_paths):
    assert real_paths["STORE_PATH"] == BACKEND / "data" / "signals" / "signals.db"
    assert real_paths["KILL_FLAG_PATH"] == BACKEND / "data" / "signals" / "kill.flag"


def test_importing_the_cycle_and_the_store_does_not_load_the_app_config():
    code = "import sys, app.signals.cycle, app.signals.store; sys.exit('app.config' in sys.modules)"

    assert subprocess.run([sys.executable, "-c", code], cwd=BACKEND).returncode == 0


def test_the_help_names_run():
    done = subprocess.run([sys.executable, "-m", "app.signals", "--help"], cwd=BACKEND, capture_output=True,
                          text=True)

    assert done.returncode == 0 and "dry run" in done.stdout
