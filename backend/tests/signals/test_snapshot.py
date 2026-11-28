"""Snapshots, the data check and the ``record`` command, against fakes and a clock that only moves when told to.
Nothing here uses the network, reads ``backend/.env`` or builds the real dependencies."""

import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.markets.calendar import MarketCalendar, load_holidays
from app.signals import __main__ as command
from app.signals.models import Candle, Contract, DataError, Quote
from app.signals.settings import load_settings
from app.signals.snapshot import (
    Snapshot,
    data_problems,
    load_snapshot,
    save_snapshot,
    take_snapshot,
    usable_contracts,
)
from app.signals.store import SignalStore
from harness.clock import ControlledClock
from harness.store import EventStore, make_session_factory
from tests.signals.fakes import FakeData

BACKEND = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(BACKEND / "config" / "signals.yaml")
IST = ZoneInfo("Asia/Kolkata")

THIS_WEEK = date(2026, 12, 1)  # a Tuesday
NEXT_WEEK = date(2026, 12, 8)
INDEX = 25691.25
STRIKES = [25200.0 + 50 * step for step in range(21)]  # 25200 to 26200
HOLIDAY = date(2026, 11, 24)
HOLIDAYS = {"NSE": {HOLIDAY}}
CALENDAR = MarketCalendar(HOLIDAYS)


def ist(month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """A moment of 2026 given in India time, as UTC."""
    return datetime(2026, month, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


MID_SESSION = ist(11, 27, 10, 0)  # a Friday


def symbol(expiry: date, strike: float, kind: str) -> str:
    return f"NIFTY{expiry:%d%b}{strike:.0f}{kind}".upper()


def quote(name: str, at: datetime, **changed) -> Quote:
    values = dict(symbol=name, last_price=100.0, bid=99.9, ask=100.1, bid_qty=650.0, ask_qty=325.0,
                  open_interest=50_000.0, volume=9_000.0, last_trade_time=at - timedelta(seconds=5), received_at=at)
    values.update(changed)
    return Quote(**values)


def market(at: datetime = MID_SESSION, cls=FakeData, **changed) -> FakeData:
    """Two weekly expiries of 21 strikes around the index, every contract quoted just before ``at``."""
    contracts = [
        Contract(symbol(expiry, strike, kind), kind, strike, expiry, 65, 0.05)
        for expiry in (THIS_WEEK, NEXT_WEEK) for strike in STRIKES for kind in ("CE", "PE")
    ]
    chain = {
        expiry: {strike: {kind: symbol(expiry, strike, kind) for kind in ("CE", "PE")} for strike in STRIKES}
        for expiry in (THIS_WEEK, NEXT_WEEK)
    }
    values = dict(
        contracts=contracts,
        index_price=INDEX,
        candles=[Candle(at - timedelta(minutes=minutes), 25650.0, 25700.0, 25600.0, 25680.0) for minutes in (15, 10)],
        strikes=chain,
        greeks={expiry: {c.symbol: {"delta": 0.4, "iv": None} for c in contracts if c.expiry == expiry}
                for expiry in (THIS_WEEK, NEXT_WEEK)},
        quotes={c.symbol: quote(c.symbol, at) for c in contracts},
    )
    values.update(changed)
    return cls(**values)


def take(data: FakeData, at: datetime = MID_SESSION, settings=SETTINGS) -> Snapshot:
    return take_snapshot(data, ControlledClock(at), settings)


def store(tmp_path: Path) -> EventStore:
    return EventStore(make_session_factory(f"sqlite:///{(tmp_path / 'snapshots.db').as_posix()}"))


# --- taking a snapshot --------------------------------------------------------------------------------------------


def test_snapshot_holds_what_was_seen():
    snap = take(market())

    assert snap.taken_at == MID_SESSION and snap.index_price == INDEX and snap.expiry == THIS_WEEK
    assert len(snap.candles) == 2 and len(snap.contracts) == len(snap.quotes) == 32
    assert set(snap.greeks) == set(snap.quotes) == {c.symbol for c in snap.contracts}
    assert {c.expiry for c in snap.contracts} == {THIS_WEEK}
    assert snap.errors == ()


@pytest.mark.parametrize("now, expected", [
    (ist(11, 30, 14, 45), THIS_WEEK),  # Monday: Tuesday is a day away
    (ist(11, 30, 15, 29), THIS_WEEK),  # days are calendar days, so only the expiry day itself is skipped
    (ist(12, 1, 10, 0), NEXT_WEEK),  # on the expiry day
])
def test_expiry_today_or_inside_minimum_is_skipped(now, expected):
    snap = take(market(now), now)

    assert snap.expiry == expected
    assert {c.expiry for c in snap.contracts} == {expected}


def test_a_larger_minimum_skips_a_nearer_expiry():
    now = ist(11, 30, 14, 45)

    assert take(market(now), now, replace(SETTINGS, min_days_to_expiry=2.0)).expiry == NEXT_WEEK


def test_the_expiry_day_is_skipped_even_with_no_minimum():
    now = ist(12, 1, 10, 0)

    assert take(market(now), now, replace(SETTINGS, min_days_to_expiry=0.0)).expiry == NEXT_WEEK


def test_the_expiry_day_is_judged_in_india_time():
    now = ist(12, 1, 0, 30)  # still 30 November in UTC

    assert take(market(now), now).expiry == NEXT_WEEK


def test_no_expiry_far_enough_away_is_a_data_error():
    with pytest.raises(DataError, match="expiry"):
        take(market(contracts=[]))


def test_the_instrument_list_is_asked_for_once():
    class Counting(FakeData):
        asked = 0

        def contracts(self, day):
            self.asked += 1
            return super().contracts(day)

    data = market(cls=Counting)
    take(data)

    assert data.asked == 1


def test_eight_strikes_each_side_are_quoted():
    snap = take(market())

    quoted = sorted({c.strike for c in snap.contracts})
    assert quoted == [25300.0 + 50 * step for step in range(16)]
    assert sum(s < INDEX for s in quoted) == sum(s > INDEX for s in quoted) == 8
    assert {(c.strike, c.kind) for c in snap.contracts} == {(s, kind) for s in quoted for kind in ("CE", "PE")}


def test_a_strike_exactly_at_the_index_is_quoted_as_well():
    snap = take(market(index_price=25700.0))

    assert sorted({c.strike for c in snap.contracts}) == [25300.0 + 50 * step for step in range(17)]


def test_candles_are_asked_from_seven_calendar_days_back():
    class Recording(FakeData):
        def candles_5m(self, start, end):
            self.asked_for = (start, end)
            return super().candles_5m(start, end)

    data = market(cls=Recording)
    take(data)

    assert data.asked_for == (ist(11, 20, 0, 0), MID_SESSION)


def test_the_snapshot_is_stamped_when_everything_is_in_hand():
    clock = ControlledClock(MID_SESSION)

    class Slow(FakeData):
        def quote(self, name):
            clock.advance(timedelta(seconds=1))
            return super().quote(name)

    snap = take_snapshot(market(cls=Slow), clock, SETTINGS)

    assert snap.taken_at == MID_SESSION + timedelta(seconds=32)


def bar(start: datetime) -> Candle:
    return Candle(start, 25650.0, 25700.0, 25600.0, 25680.0)


@pytest.mark.parametrize("slow_part", ["candles_5m", "quote"])
def test_a_candle_still_forming_when_asked_for_is_not_kept(slow_part):
    asked = ist(11, 27, 9, 35, 56)  # the 09:30 bar is 4 seconds short of settled
    clock = ControlledClock(asked)

    class Slow(FakeData):
        def candles_5m(self, start, end):
            answer = super().candles_5m(start, end)
            if slow_part == "candles_5m":
                clock.advance(timedelta(seconds=8))
            return answer

        def quote(self, name):
            if slow_part == "quote":
                clock.advance(timedelta(seconds=1))
            return super().quote(name)

    done, forming = bar(ist(11, 27, 9, 25)), bar(ist(11, 27, 9, 30))

    snap = take_snapshot(market(asked, cls=Slow, candles=[done, forming]), clock, SETTINGS)

    assert snap.taken_at >= ist(11, 27, 9, 36)  # by then the 09:30 bar looks completed
    assert snap.candles == (done,)


@pytest.mark.parametrize("past_its_end, kept", [(0, False), (30, False), (59, False), (60, True), (61, True)])
def test_a_candle_is_completed_once_it_has_settled_after_its_end(past_its_end, kept):
    last = bar(MID_SESSION - timedelta(minutes=5, seconds=past_its_end))

    assert take(market(candles=[last])).candles == ((last,) if kept else ())


def test_the_settle_time_of_a_candle_is_a_setting():
    last = bar(MID_SESSION - timedelta(minutes=5, seconds=90))
    longer = replace(SETTINGS, candle_settle_seconds=120)

    assert take(market(candles=[last]), settings=longer).candles == ()


def test_completed_candles_from_outside_the_session_are_kept():
    outside = [bar(ist(11, 26, 9, 0)), bar(ist(11, 26, 15, 55))]

    assert take(market(candles=outside)).candles == tuple(outside)


def test_one_failed_quote_is_recorded_not_fatal():
    data = market()
    failing = symbol(THIS_WEEK, 25700.0, "CE")
    data.quotes[failing] = DataError(f"quote {failing} failed")

    snap = take(data)

    assert len(snap.contracts) == 32 and len(snap.quotes) == 31 and failing not in snap.quotes
    assert len(snap.errors) == 1 and failing in snap.errors[0]


class Refusing(FakeData):
    """Refuses the quotes whose turn (counted from 0) is in ``turns``."""

    turns: frozenset = frozenset()
    asked = 0

    def quote(self, name):
        turn, self.asked = self.asked, self.asked + 1
        if turn in self.turns:
            raise DataError(f"quote {name} failed")
        return super().quote(name)


def test_three_failed_quotes_in_a_row_give_up_the_rest():
    data = market(cls=Refusing)
    data.turns = frozenset(range(5, 32))

    snap = take(data)

    assert data.asked == 8
    assert len(snap.quotes) == 5 and len(snap.contracts) == 32
    assert len(snap.errors) == 4 and "24" in snap.errors[-1] and "gave up" in snap.errors[-1]


def test_failed_quotes_that_are_not_in_a_row_do_not_give_up():
    data = market(cls=Refusing)
    data.turns = frozenset({0, 1, 3, 4, 6, 7})

    snap = take(data)

    assert data.asked == 32 and len(snap.quotes) == 26 and len(snap.errors) == 6


@pytest.mark.parametrize("changed, empty", [
    ({"index_price": None}, ("contracts", "quotes", "greeks")),
    ({"index_price": 0.0}, ("contracts", "quotes", "greeks")),
    ({"strikes": {}}, ("contracts", "quotes", "greeks")),
    ({"greeks": {}}, ("greeks",)),
])
def test_a_part_that_cannot_be_read_is_recorded_not_fatal(changed, empty):
    snap = take(market(**changed))

    assert len(snap.errors) == 1
    for name in empty:
        assert not getattr(snap, name)
    assert len(snap.candles) == 2
    if "index_price" in changed:
        assert snap.index_price is None


def test_failed_candles_are_recorded_and_the_quotes_still_taken():
    class NoCandles(FakeData):
        def candles_5m(self, start, end):
            raise DataError("candles failed")

    snap = take(market(cls=NoCandles))

    assert snap.candles == () and len(snap.quotes) == 32 and snap.errors == ("candles failed",)


def test_a_chain_symbol_missing_from_the_instrument_list_is_recorded():
    data = market()
    unlisted = symbol(THIS_WEEK, 25700.0, "PE")
    data.contract_list = [c for c in data.contract_list if c.symbol != unlisted]

    snap = take(data)

    assert len(snap.contracts) == len(snap.quotes) == 31
    assert len(snap.errors) == 1 and unlisted in snap.errors[0]


# --- storing ------------------------------------------------------------------------------------------------------


def test_snapshot_round_trips_through_the_event_store(tmp_path):
    data = market()
    first = symbol(THIS_WEEK, 25300.0, "CE")
    data.quotes[first] = quote(first, MID_SESSION, last_price=None, bid=None, bid_qty=None, open_interest=None,
                               volume=None, last_trade_time=None)
    data.quotes[symbol(THIS_WEEK, 25300.0, "PE")] = DataError("quote failed")
    snap = take(data)
    events = store(tmp_path)

    key = save_snapshot(events, snap)

    assert key == snap.taken_at.isoformat()
    assert load_snapshot(store(tmp_path), key) == snap  # through the file, not an object kept in memory
    (item,) = events.as_of(snap.taken_at, kinds=["signal_snapshot"])
    assert item.key == key and item.event_time == item.available_time == snap.taken_at


def test_each_key_loads_its_own_snapshot(tmp_path):
    events = store(tmp_path)
    first = take(market())
    later = MID_SESSION + timedelta(microseconds=1)
    second = take(market(later, index_price=25701.0), later)
    keys = [save_snapshot(events, first), save_snapshot(events, second)]

    assert [load_snapshot(events, key) for key in keys] == [first, second]


def test_loading_a_snapshot_that_is_not_there_is_refused(tmp_path):
    events = store(tmp_path)
    save_snapshot(events, take(market()))

    for later in (timedelta(seconds=-60), timedelta(seconds=60)):
        with pytest.raises(KeyError):
            load_snapshot(events, (MID_SESSION + later).isoformat())


# --- the data check -----------------------------------------------------------------------------------------------


def problems(snap: Snapshot, now: datetime = MID_SESSION) -> list[str]:
    return data_problems(snap, now, SETTINGS, CALENDAR)


def test_a_good_snapshot_has_no_problem():
    snap = take(market())

    assert problems(snap) == []
    assert [(c, q) for c, q in usable_contracts(snap, MID_SESSION, SETTINGS)] == [
        (c, snap.quotes[c.symbol]) for c in snap.contracts
    ]


def test_zero_index_price_is_a_problem():
    snap = take(market())

    for price in (0.0, None):
        assert problems(replace(snap, index_price=price)) == ["index_missing"]
    assert "index_missing" in problems(take(market(index_price=0.0)))


def test_missing_candles_are_a_problem():
    assert problems(replace(take(market()), candles=())) == ["no_candles"]


def test_stale_and_depthless_contracts_are_dropped_and_named():
    data = market()
    names = [symbol(THIS_WEEK, strike, "CE") for strike in (25300.0, 25350.0, 25400.0, 25450.0, 25500.0, 25550.0,
                                                            25600.0, 25650.0)]
    old, never, no_bid, no_ask, zero_ask, no_price, edge, both = names
    changes = {
        old: {"last_trade_time": MID_SESSION - timedelta(seconds=121)},
        never: {"last_trade_time": None},
        no_bid: {"bid": None},
        no_ask: {"ask": None},
        zero_ask: {"ask": 0.0},
        no_price: {"last_price": None},
        edge: {"last_trade_time": MID_SESSION - timedelta(seconds=120)},
        both: {"last_trade_time": None, "bid": None, "ask": None},
    }
    for name, changed in changes.items():
        data.quotes[name] = quote(name, MID_SESSION, **changed)
    snap = take(data)

    assert sorted(problems(snap)) == sorted([
        f"stale_quote:{old}", f"stale_quote:{never}", f"no_depth:{no_bid}", f"no_depth:{no_ask}",
        f"no_depth:{zero_ask}", f"stale_quote:{no_price}", f"stale_quote:{both}", f"no_depth:{both}",
    ])
    usable = {c.symbol for c, _ in usable_contracts(snap, MID_SESSION, SETTINGS)}
    assert len(usable) == 32 - 7 and edge in usable
    assert not usable & (set(names) - {edge})


def test_staleness_is_measured_from_the_time_of_the_check():
    snap = take(market())
    later = MID_SESSION + timedelta(seconds=116)  # the trades were 5 seconds old at MID_SESSION

    assert usable_contracts(snap, later, SETTINGS) == []
    found = problems(snap, later)
    assert found[-1] == "no_quotes" and len(found) == 33


def test_a_snapshot_without_quotes_is_a_problem():
    assert problems(replace(take(market()), quotes={})) == ["no_quotes"]


@pytest.mark.parametrize("now", [
    ist(11, 28, 10, 0),  # Saturday
    ist(11, 29, 10, 0),  # Sunday
    ist(11, 24, 10, 0),  # listed holiday, a Tuesday
    ist(11, 27, 9, 14, 59),
    ist(11, 27, 15, 30),
])
def test_weekend_and_listed_holiday_are_closed(now):
    assert problems(take(market(now), now), now) == ["market_closed"]


def test_the_shipped_holiday_file_lists_the_nse_days_of_2026():
    holidays = load_holidays(str(BACKEND / "config" / "market_holidays.yaml"))

    assert holidays["NSE"] == {date.fromisoformat(f"2026-{day}") for day in (
        "01-15 01-26 03-03 03-26 03-31 04-03 04-14 05-01 05-28 06-26 09-14 10-02 10-20 11-10 11-24 12-25".split())}
    assert holidays["NYSE"] == set()


# --- the record command -------------------------------------------------------------------------------------------


class Run:
    """``record`` on a fake market, with a clock that moves only while the command sleeps."""

    def __init__(self, tmp_path: Path, start: datetime, data: FakeData = None, holidays=None) -> None:
        self.clock = ControlledClock(start)
        self.data = data if data is not None else market(start)
        self.events = store(tmp_path)
        self.holidays = HOLIDAYS if holidays is None else holidays
        self.holidays_path = tmp_path / "market_holidays.yaml"
        self.signals = SignalStore(tmp_path / "signals.db")
        self.kill_flag = tmp_path / "kill.flag"
        self.slept = []

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0 and len(self.slept) < 1000
        self.slept.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))

    def deps(self) -> command.Deps:
        return command.Deps(settings=SETTINGS, data=self.data, events=self.events, holidays=self.holidays,
                            holidays_path=self.holidays_path, clock=self.clock, sleep=self.sleep,
                            store=self.signals, kill_flag=self.kill_flag,
                            run_lock=self.kill_flag.with_name("run.lock"))

    def record(self) -> int:
        return command.main(["record"], deps_factory=self.deps)

    def saved(self) -> list:
        return self.events.as_of(self.clock(), kinds=["signal_snapshot"])


@pytest.mark.parametrize("holidays", [{}, {"NSE": set()}, {"NSE": {date(2025, 12, 25)}, "NYSE": {date(2026, 1, 1)}}])
def test_record_refuses_when_no_nse_holiday_is_listed_for_the_year(tmp_path, capsys, holidays):
    run = Run(tmp_path, MID_SESSION, holidays=holidays)

    assert run.record() == 2

    output = capsys.readouterr().out
    assert str(run.holidays_path) in output and "2026" in output
    assert run.saved() == [] and run.slept == []


@pytest.mark.parametrize("start", [ist(11, 28, 10, 0), ist(11, 24, 8, 0), ist(11, 27, 15, 30), ist(11, 27, 18, 0)])
def test_record_says_so_and_stops_when_there_is_nothing_to_record(tmp_path, capsys, start):
    run = Run(tmp_path, start)

    assert run.record() == 0

    assert len(capsys.readouterr().out.splitlines()) == 1
    assert run.saved() == [] and run.slept == []


def test_record_takes_a_snapshot_each_cycle_until_the_close(tmp_path, capsys):
    run = Run(tmp_path, ist(11, 27, 15, 27))

    assert run.record() == 0

    assert [item.available_time for item in run.saved()] == [ist(11, 27, 15, minute) for minute in (27, 28, 29)]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4 and "closed" in lines[-1]
    assert lines[0] == "15:27:00  index 25691.25  expiry 2026-12-01  usable 32 of 32  errors 0"
    # The fake market stopped trading at 15:26:55, so by 15:29 every trade is older than 120 seconds.
    assert lines[2] == "15:29:00  index 25691.25  expiry 2026-12-01  usable 0 of 32  errors 0"


def test_the_line_counts_usable_quotes_and_errors(tmp_path, capsys):
    start = ist(11, 27, 15, 29)
    data = market(start, index_price=INDEX)
    data.quotes[symbol(THIS_WEEK, 25700.0, "CE")] = DataError("quote failed")
    stale = symbol(THIS_WEEK, 25750.0, "CE")
    data.quotes[stale] = quote(stale, start, last_trade_time=None)

    assert Run(tmp_path, start, data).record() == 0

    assert capsys.readouterr().out.splitlines()[0] == (
        "15:29:00  index 25691.25  expiry 2026-12-01  usable 30 of 31  errors 1: NIFTY01DEC25700CE: quote failed")


def test_a_snapshot_without_an_index_price_is_still_saved(tmp_path, capsys):
    start = ist(11, 27, 15, 29)
    run = Run(tmp_path, start, market(start, index_price=None))

    assert run.record() == 0

    assert len(run.saved()) == 1
    assert capsys.readouterr().out.splitlines()[0] == (
        "15:29:00  index -  expiry 2026-12-01  usable 0 of 0  errors 1: index price: none given")


def test_the_line_shows_the_first_error_only_on_one_line_and_cut_short(tmp_path, capsys):
    start = ist(11, 27, 15, 29)

    class Failing(FakeData):
        def index_price(self):
            raise DataError("Groww login failed:\n  Refused \t" + "x" * 300)

        def candles_5m(self, start, end):
            raise DataError("candles failed")

    assert Run(tmp_path, start, market(start, cls=Failing)).record() == 0

    first, closed = capsys.readouterr().out.splitlines()
    shown = "Groww login failed: Refused " + "x" * 172  # 200 characters
    assert first == f"15:29:00  index -  expiry 2026-12-01  usable 0 of 0  errors 2: {shown}"
    assert "closed" in closed


def test_the_time_a_cycle_took_comes_out_of_the_wait(tmp_path):
    start = ist(11, 27, 15, 28)
    run = Run(tmp_path, start)

    class Slow(FakeData):
        def index_price(self):
            run.clock.advance(timedelta(seconds=7))
            return super().index_price()

    run.data = market(start, cls=Slow)

    assert run.record() == 0
    assert run.slept == [53.0, 53.0]


def test_a_cycle_longer_than_its_period_is_followed_at_once(tmp_path):
    start = ist(11, 27, 15, 27)
    run = Run(tmp_path, start)

    class VerySlow(FakeData):
        def index_price(self):
            run.clock.advance(timedelta(seconds=90))
            return super().index_price()

    run.data = market(start, cls=VerySlow)

    assert run.record() == 0
    assert run.slept == [0.0, 0.0] and len(run.saved()) == 2


def test_record_waits_for_the_open(tmp_path, capsys):
    run = Run(tmp_path, ist(11, 27, 9, 12, 30), market(ist(11, 27, 9, 15)))

    class Stop(FakeData):
        def contracts(self, day):
            if run.clock() > ist(11, 27, 9, 15):
                raise KeyboardInterrupt
            return super().contracts(day)

    run.data = market(ist(11, 27, 9, 15), cls=Stop)

    assert run.record() == 130

    assert [item.available_time for item in run.saved()] == [ist(11, 27, 9, 15)]
    assert run.slept[:3] == [60.0, 60.0, 30.0]
    lines = capsys.readouterr().out.splitlines()
    assert "09:15" in lines[0] and sum("Waiting" in line for line in lines) == 1


@pytest.mark.parametrize("error, shown", [
    (DataError("index price failed:\nTimeout"), "index price failed: Timeout"),
    (RuntimeError("token=super-secret-value"), "RuntimeError"),
])
def test_a_failed_cycle_is_one_line_and_recording_goes_on(tmp_path, capsys, error, shown):
    start = ist(11, 27, 15, 28)

    class FailsOnce(FakeData):
        failed = False

        def contracts(self, day):
            if not self.failed:
                self.failed = True
                raise error
            return super().contracts(day)

    run = Run(tmp_path, start, market(start, cls=FailsOnce))

    assert run.record() == 0

    output = capsys.readouterr().out
    lines = output.splitlines()
    assert len(lines) == 3 and lines[0].startswith("15:28:00") and shown in lines[0]
    assert "super-secret-value" not in output
    assert [item.available_time for item in run.saved()] == [ist(11, 27, 15, 29)]


def test_a_snapshot_that_cannot_be_saved_does_not_stop_recording(tmp_path, capsys):
    run = Run(tmp_path, ist(11, 27, 15, 28))

    class Broken(EventStore):
        def add(self, *args, **kwargs):
            raise OSError("disk full at a path nobody needs to see")

    run.events = Broken(make_session_factory())

    assert run.record() == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and all("cycle failed: OSError" in line for line in lines[:2])


def test_ctrl_c_stops_with_130(tmp_path, capsys):
    run = Run(tmp_path, MID_SESSION)

    def interrupted(seconds):
        raise KeyboardInterrupt

    run.sleep = interrupted

    assert run.record() == 130
    assert len(run.saved()) == 1
    assert "Stopped" in capsys.readouterr().out


@pytest.mark.parametrize("error, shown", [
    (command.SetupError("GROWW_API_KEY is not set"), "GROWW_API_KEY is not set"),
    (ValueError("key=super-secret-value"), "ValueError"),
])
def test_a_start_that_fails_says_why_without_secrets(capsys, error, shown):
    def failing():
        raise error

    assert command.main(["record"], deps_factory=failing) == 2

    output = capsys.readouterr().out
    assert shown in output and "super-secret-value" not in output and len(output.splitlines()) == 1


def test_a_command_must_be_named():
    def never():
        raise AssertionError("nothing is built without a command")

    for arguments in ([], ["trade"]):
        with pytest.raises(SystemExit) as stopped:
            command.main(arguments, deps_factory=never)
        assert stopped.value.code == 2


def test_files_are_found_from_the_package_not_the_working_directory(real_paths):
    assert real_paths["DATA_DIR"] == BACKEND / "data" / "signals"
    assert command.SETTINGS_PATH == BACKEND / "config" / "signals.yaml"
    assert command.HOLIDAYS_PATH == BACKEND / "config" / "market_holidays.yaml"


def test_importing_the_command_does_not_load_the_app_config():
    code = "import sys, app.signals.__main__, app.signals.snapshot; sys.exit('app.config' in sys.modules)"

    assert subprocess.run([sys.executable, "-c", code], cwd=BACKEND).returncode == 0


def test_the_package_runs_as_a_command():
    done = subprocess.run([sys.executable, "-m", "app.signals", "--help"], cwd=BACKEND, capture_output=True,
                          text=True)

    assert done.returncode == 0 and "record" in done.stdout
