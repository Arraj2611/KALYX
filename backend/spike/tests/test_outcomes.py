from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from laya_shadow.fill import fill_pending
from laya_shadow.models import ShadowInference, make_session_factory
from laya_shadow.outcomes import (
    adjusted_return,
    align_t0,
    forward_return,
    label_window,
    materiality_threshold,
)

UTC = timezone.utc


def utc(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def test_align_t0_inside_session_unchanged():  # Wed 10:30 IST
    t = utc(2026, 10, 28, 5, 0)
    assert align_t0(t) == t


def test_align_t0_after_close_moves_to_next_open():  # Wed 16:30 IST -> Thu 09:15 IST
    assert align_t0(utc(2026, 10, 28, 11, 0)) == utc(2026, 10, 29, 3, 45)


def test_align_t0_friday_evening_moves_to_monday_open():  # Fri 17:30 IST -> Mon 09:15 IST
    assert align_t0(utc(2026, 10, 30, 12, 0)) == utc(2026, 11, 2, 3, 45)


def test_align_t0_early_morning_moves_to_same_day_open():  # Wed 07:30 IST -> Wed 09:15 IST
    assert align_t0(utc(2026, 10, 28, 2, 0)) == utc(2026, 10, 28, 3, 45)


def _hourly(values, start=utc(2026, 10, 28, 3, 45)):
    idx = pd.DatetimeIndex([start + timedelta(hours=i) for i in range(len(values))])
    return pd.Series(values, index=idx, dtype=float)


def test_forward_return_basic():
    prices = _hourly([100, 101, 103, 104])
    assert forward_return(prices, utc(2026, 10, 28, 4, 45), timedelta(hours=1)) == pytest.approx(103 / 101 - 1)


def test_forward_return_missing_bar_returns_none():
    prices = _hourly([100, 101])
    assert forward_return(prices, utc(2026, 10, 28, 4, 45), timedelta(hours=1)) is None
    assert forward_return(prices, utc(2026, 10, 28, 8, 45), timedelta(hours=1)) is None


def test_adjusted_return_subtracts_index():
    stock, index = _hourly([100, 102]), _hourly([100, 101])
    t0 = utc(2026, 10, 28, 3, 45)
    assert adjusted_return(stock, index, t0, timedelta(hours=1)) == pytest.approx(0.02 - 0.01)
    assert adjusted_return(stock, _hourly([100]), t0, timedelta(hours=1)) is None


RETURNS = [0.001, 0.002, 0.003, 0.004, 0.005, 0.006]


def _history(days):
    """Business days of 7 hourly bars (09:15-15:15 IST); within a day the 1h returns cycle RETURNS."""
    stock, index = {}, {}
    day = utc(2026, 8, 3, 3, 45)
    made = 0
    while made < days:
        if day.weekday() < 5:
            price = 100.0
            for k in range(7):
                ts = day + timedelta(hours=k)
                stock[ts], index[ts] = price, 100.0
                if k < 6:
                    price *= 1 + RETURNS[k]
            made += 1
        day += timedelta(days=1)
    return pd.Series(stock), pd.Series(index), day


def test_materiality_threshold_is_75th_percentile():
    stock, index, end = _history(30)
    assert materiality_threshold(stock, index, end) == pytest.approx(np.percentile(np.tile(RETURNS, 100), 75), rel=1e-6)


def test_threshold_none_when_history_short():
    stock, index, end = _history(5)
    assert materiality_threshold(stock, index, end) is None


class FakeFetcher:
    def __init__(self, series=None):
        self.series = series or {}

    def fetch(self, ticker, interval):
        empty = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
        return self.series.get((ticker, interval), empty)


SYMBOLS = {"RELIANCE": {"symbol": "RELIANCE", "ticker": "RELIANCE.NS", "keywords": ["Reliance"]}}


def _row(factory, published_at, symbol="RELIANCE", headline="h"):
    with factory() as s:
        s.add(ShadowInference(symbol=symbol, headline=headline, headline_hash=headline, published_at=published_at))
        s.commit()


def _quarter_hour_day(start, prices):
    idx = pd.DatetimeIndex([start + timedelta(minutes=15 * k) for k in range(len(prices))])
    return pd.Series(prices, index=idx, dtype=float)


def _fetcher(stock_h, index_h, stock_q, index_q):
    return FakeFetcher({
        ("RELIANCE.NS", "1h"): stock_h, ("^NSEI", "1h"): index_h,
        ("RELIANCE.NS", "15m"): stock_q, ("^NSEI", "15m"): index_q,
    })


def test_fill_marks_unfillable_after_three_attempts_when_row_older_than_available_bars():
    factory = make_session_factory("sqlite://")
    _row(factory, utc(2026, 8, 3, 5, 0))
    q = _quarter_hour_day(utc(2026, 10, 27, 3, 45), [100.0] * 25)
    fetcher = _fetcher(q, q, q, q)
    now = utc(2026, 10, 28, 12, 0)
    for _ in range(3):
        fill_pending(factory, fetcher, SYMBOLS, now)
    with factory() as s:
        row = s.query(ShadowInference).one()
    assert row.fill_attempts == 3 and row.unfillable is True and row.ret_1h is None


def test_price_outage_does_not_burn_attempts():
    factory = make_session_factory("sqlite://")
    _row(factory, utc(2026, 10, 20, 5, 0))
    now = utc(2026, 10, 28, 12, 0)
    for _ in range(5):
        counts = fill_pending(factory, FakeFetcher(), SYMBOLS, now)
    with factory() as s:
        row = s.query(ShadowInference).one()
    assert row.fill_attempts == 0 and row.unfillable is False and counts["no_data"] == 1


def test_ret_1h_measured_from_fine_bars_not_next_hourly_bar():
    stock_h, index_h, end = _history(30)
    day = utc(2026, 9, 1, 3, 45)
    stock_q = _quarter_hour_day(day, [100.0 + k for k in range(25)])
    index_q = _quarter_hour_day(day, [100.0] * 25)
    factory = make_session_factory("sqlite://")
    _row(factory, utc(2026, 9, 1, 5, 10))  # 10:40 IST
    fill_pending(factory, _fetcher(stock_h, index_h, stock_q, index_q), SYMBOLS, utc(2026, 9, 3, 12, 0))
    with factory() as s:
        row = s.query(ShadowInference).one()
    assert row.ret_1h == pytest.approx(110 / 106 - 1)  # 10:45 IST bar open -> 11:45 IST bar open
    assert row.material is True  # 4.8% move vs 0.5% threshold
    assert row.off_hours is False and row.outcome_filled_at is not None


def test_off_hours_flag_set_for_after_close_headline():
    stock_h, index_h, end = _history(30)
    day = utc(2026, 9, 2, 3, 45)
    stock_q = _quarter_hour_day(day, [100.0 + k for k in range(25)])
    index_q = _quarter_hour_day(day, [100.0] * 25)
    factory = make_session_factory("sqlite://")
    _row(factory, utc(2026, 9, 1, 12, 0))  # 17:30 IST Tuesday -> aligned to Wed 09:15 IST
    fill_pending(factory, _fetcher(stock_h, index_h, stock_q, index_q), SYMBOLS, utc(2026, 9, 5, 12, 0))
    with factory() as s:
        row = s.query(ShadowInference).one()
    assert row.off_hours is True and row.ret_1h == pytest.approx(104 / 100 - 1)


# ---- headlines whose label hour runs past the close ------------------------------------------------------------
# 2026-09-01 is a Tuesday. Sessions: 25 quarter-hour bars, 09:15 to 15:15 IST (03:45 to 09:45 UTC).

TUE, WED, THU = utc(2026, 9, 1, 3, 45), utc(2026, 9, 2, 3, 45), utc(2026, 9, 3, 3, 45)


def _bars(*opens):
    return pd.DatetimeIndex([day + timedelta(minutes=15 * k) for day in opens for k in range(25)])


@pytest.mark.parametrize(
    ("t0", "expected"),
    [
        # 10:40 IST: the whole hour is in the session
        (utc(2026, 9, 1, 5, 10), (utc(2026, 9, 1, 5, 10), utc(2026, 9, 1, 6, 10), False)),
        # 14:15 IST: ends exactly on the last bar, still in the session
        (utc(2026, 9, 1, 8, 45), (utc(2026, 9, 1, 8, 45), utc(2026, 9, 1, 9, 45), False)),
        # 14:37 IST: 7 minutes are left over after the 15:30 close and run from the next open
        (utc(2026, 9, 1, 9, 7), (utc(2026, 9, 1, 9, 7), utc(2026, 9, 2, 3, 52), True)),
        # 14:20 IST: ends 15:20, after the last bar but before the close: priced at the next open
        (utc(2026, 9, 1, 8, 50), (utc(2026, 9, 1, 8, 50), utc(2026, 9, 2, 3, 45), True)),
        # 15:20 IST: no price at or after it that day, so the hour starts at the next open
        (utc(2026, 9, 1, 9, 50), (utc(2026, 9, 2, 3, 45), utc(2026, 9, 2, 4, 45), True)),
    ],
    ids=["mid-day", "ends-on-last-bar", "carried", "ends-before-close", "after-last-bar"],
)
def test_label_window_carries_the_rest_of_the_hour_into_the_next_session(t0, expected):
    assert label_window(t0, _bars(TUE, WED)) == expected


def test_label_window_moves_a_holiday_to_the_next_session():
    # Wednesday has no bars (a holiday align_t0 does not know about)
    assert label_window(WED, _bars(TUE, THU)) == (THU, THU + timedelta(hours=1), False)


@pytest.mark.parametrize("t0", [utc(2026, 9, 2, 9, 7), utc(2026, 9, 2, 9, 50), THU],
                         ids=["rest-of-hour", "start", "no-bars-that-day-yet"])
def test_label_window_waits_when_the_next_session_is_not_in_the_bars_yet(t0):
    assert label_window(t0, _bars(TUE, WED)) is None


def test_label_window_leaves_a_time_older_than_the_bars_alone():
    old = utc(2026, 8, 3, 9, 7)
    assert label_window(old, _bars(TUE, WED)) == (old, old + timedelta(hours=1), False)


def _late_fixture(published, days=(TUE, WED), attempts=0):
    stock_h, index_h, _ = _history(30)
    idx = _bars(*days)
    stock_q = pd.Series([100.0 + k for k in range(len(idx))], index=idx)
    index_q = pd.Series(100.0, index=idx)
    factory = make_session_factory("sqlite://")
    _row(factory, published)
    with factory() as s:
        s.query(ShadowInference).one().fill_attempts = attempts
        s.commit()
    return factory, _fetcher(stock_h, index_h, stock_q, index_q)


def _only_row(factory):
    with factory() as s:
        return s.query(ShadowInference).one()


def test_a_late_headline_on_its_last_attempt_is_filled_and_marked():
    factory, fetcher = _late_fixture(utc(2026, 9, 1, 9, 7), attempts=2)  # 14:37 IST
    counts = fill_pending(factory, fetcher, SYMBOLS, utc(2026, 9, 5, 12, 0))
    row = _only_row(factory)
    assert counts["filled"] == 1 and row.unfillable is False
    assert row.crosses_close is True and row.off_hours is False
    # first bar at or after 14:37 is 14:45 (bar 22); the hour ends 09:22 next day -> 09:30 bar (bar 26)
    assert row.ret_1h == pytest.approx(126 / 122 - 1)


def test_a_headline_in_the_last_minutes_is_labeled_from_the_next_open_with_no_end_of_day_return():
    factory, fetcher = _late_fixture(utc(2026, 9, 1, 9, 50))  # 15:20 IST
    fill_pending(factory, fetcher, SYMBOLS, utc(2026, 9, 5, 12, 0))
    row = _only_row(factory)
    assert row.crosses_close is True and row.off_hours is True
    assert row.ret_1h == pytest.approx(129 / 125 - 1)


def test_a_late_headline_is_not_charged_an_attempt_before_the_next_session_has_prices():
    factory, fetcher = _late_fixture(utc(2026, 9, 1, 9, 7), days=(TUE,), attempts=2)
    counts = fill_pending(factory, fetcher, SYMBOLS, utc(2026, 9, 5, 12, 0))
    row = _only_row(factory)
    assert counts["no_data"] == 1 and row.fill_attempts == 2 and row.unfillable is False


def test_a_headline_just_before_the_last_bar_gets_no_zero_end_of_day_return():
    factory, fetcher = _late_fixture(utc(2026, 9, 1, 9, 35))  # 15:05 IST: first price is the 15:15 bar itself
    fill_pending(factory, fetcher, SYMBOLS, utc(2026, 9, 5, 12, 0))
    row = _only_row(factory)
    assert row.ret_1h is not None and row.ret_eod is None


def test_an_in_session_headline_is_marked_as_not_crossing():
    factory, fetcher = _late_fixture(utc(2026, 9, 1, 5, 10))
    fill_pending(factory, fetcher, SYMBOLS, utc(2026, 9, 5, 12, 0))
    row = _only_row(factory)
    assert row.crosses_close is False and row.ret_eod == pytest.approx(124 / 106 - 1)
