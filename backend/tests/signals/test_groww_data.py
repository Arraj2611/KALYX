"""The read-only Groww client against a fake SDK that returns the shapes seen on 2026-11-27. Nothing here uses
the network: the SDK is a fake and the instrument download is patched."""

import inspect
import math
import re
import subprocess
import sys
import traceback
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pyotp
import pytest
import requests
from growwapi import GrowwAPI
from growwapi.groww.exceptions import (
    GrowwAPIAuthenticationException,
    GrowwAPIAuthorisationException,
    GrowwAPIException,
    GrowwAPIRateLimitException,
)
from pydantic import SecretStr

from app.signals.groww_data import GrowwData
from app.signals.models import Candle, Contract, DataError, Quote
from app.signals.settings import load_settings
from harness.clock import ControlledClock
from tests.signals.fakes import FakeData

BACKEND = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(BACKEND / "config" / "signals.yaml")
IST = ZoneInfo("Asia/Kolkata")

API_KEY = "eyJraWQiOiJmYWtlIn0.eyJzdWIiOiJmYWtlLWtleSJ9.c2lnbmF0dXJlLWZha2U"
TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
TOKEN = "fake-access-token-0123456789"

EXPIRY = date(2026, 12, 1)


def ist(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """A moment on a day of November 2026, given in India time, as UTC."""
    return datetime(2026, 11, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


START = ist(27, 9, 15)

QUOTE = {
    "average_price": 139.8,
    "bid_price": None,
    "offer_price": None,
    "bid_quantity": None,
    "offer_quantity": None,
    "depth": {
        "buy": [{"price": 140.2, "quantity": 3185, "orderCount": None}, {"price": 140.15, "quantity": 65}],
        "sell": [{"price": 140.55, "quantity": 390, "orderCount": None}, {"price": 140.6, "quantity": 130}],
    },
    "last_price": 140.55,
    "open_interest": 153073.0,
    "volume": 1971950,
    "last_trade_time": 1795764883,
}


def _leg(symbol: str, delta: float) -> dict:
    return {
        "trading_symbol": symbol,
        "ltp": 0,
        "open_interest": 0,
        "volume": 0,
        "greeks": {"delta": delta, "gamma": 0.001, "theta": -18.9446, "vega": 10.821, "rho": 1.3398, "iv": 14.3584},
    }


CHAIN = {
    "underlying_ltp": 25691.25,
    "strikes": {
        "25700": {"CE": _leg("NIFTY26D0125700CE", 0.4707), "PE": _leg("NIFTY26D0125700PE", -0.5293)},
        "25750": {"CE": _leg("NIFTY26D0125750CE", 0.3911)},
    },
}

CANDLES = {"candles": [
    ["2026-11-27T09:20:00", 25650.0, 25670.5, 25640.0, 25660.0, 0, None],
    ["2026-11-27T09:15:00", 25600.0, 25655.0, 25590.0, 25650.0, 0, None],
]}

CSV_COLUMNS = (
    "exchange,exchange_token,trading_symbol,groww_symbol,name,instrument_type,segment,series,isin,underlying_symbol,"
    "underlying_exchange_token,expiry_date,strike_price,lot_size,tick_size,freeze_quantity,is_reserved,buy_allowed,"
    "sell_allowed,internal_trading_symbol,is_intraday"
)


def _row(symbol, kind, underlying="NIFTY", expiry="2026-12-01", strike="25700", lot="65", tick="0.05",
         exchange="NSE", segment="FNO") -> str:
    return (f"{exchange},1,{symbol},{exchange}-{symbol},,{kind},{segment},,,{underlying},26000,{expiry},{strike},"
            f"{lot},{tick},1800,0,1,1,{symbol},0")


def _csv(*rows: str) -> bytes:
    return "\n".join((CSV_COLUMNS,) + rows).encode("utf-8")


INSTRUMENTS = _csv(
    "NSE,2885,RELIANCE,NSE-RELIANCE,Reliance,EQ,CASH,EQ,INE002A01018,,,,,1,0.1,,0,1,1,RELIANCE-EQ,1",
    _row("NIFTY26D0125700PE", "PE"),
    _row("NIFTY26D0125700CE", "CE"),
    _row("NIFTY26D0825800CE", "CE", expiry="2026-12-08", strike="25800"),
    _row("NIFTY26NOV25700CE", "CE", expiry="2026-11-26"),
    _row("NIFTY26DECFUT", "FUT", expiry="2026-12-29", strike=""),
    _row("BANKNIFTY26DEC58000CE", "CE", underlying="BANKNIFTY", strike="58000", lot="30"),
    _row("SENSEX26D0385000CE", "CE", underlying="SENSEX", exchange="BSE"),
)


class FakeSdk:
    """Stands in for the ``GrowwAPI`` class: ``get_access_token`` on it, calling it builds the logged-in object.

    Every request is noted with the clock time. A response that is an exception is raised; a list queued in
    ``failures[name]`` is raised one at a time before the responses resume.
    """

    def __init__(self, clock=None, **responses):
        self.clock = clock or ControlledClock(START)
        self.responses = {
            "get_ltp": {"NSE_NIFTY": 25691.2},
            "get_historical_candles": CANDLES,
            "get_option_chain": CHAIN,
            "get_quote": QUOTE,
        }
        self.responses.update(responses)
        self.failures: dict[str, list] = {}
        self.requests: list[tuple[str, datetime]] = []
        self.calls: list[tuple[str, dict]] = []
        self.token = TOKEN
        self.built: list[str] = []  # the token of every logged-in object built

    def _request(self, name: str, kwargs: dict):
        self.requests.append((name, self.clock()))
        self.calls.append((name, kwargs))
        queued = self.failures.get(name)
        if queued:
            raise queued.pop(0)

    def count(self, name: str) -> int:
        return sum(1 for sent, _ in self.requests if sent == name)

    def get_access_token(self, api_key, totp=None, secret=None):
        self._request("get_access_token", {"api_key": api_key, "totp": totp, "secret": secret})
        return self.token

    def __call__(self, token):
        self.built.append(token)  # building sends no request: the changelog step is switched off
        return _FakeApi(self)


class _FakeApi:
    def __init__(self, sdk: FakeSdk):
        self._sdk = sdk

    def __getattr__(self, name):
        if name not in self._sdk.responses:
            raise AttributeError(name)

        def method(**kwargs):
            self._sdk._request(name, kwargs)
            response = self._sdk.responses[name]
            if isinstance(response, BaseException):
                raise response
            return response

        return method


class Sleeper:
    """``time.sleep`` that moves the controlled clock instead of waiting."""

    def __init__(self, clock: ControlledClock):
        self.clock = clock
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        assert seconds > 0
        self.waits.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))


class Download:
    """Stands in for ``httpx.get`` of the instrument list."""

    def __init__(self, *bodies):
        self.bodies = list(bodies) or [INSTRUMENTS]
        self.urls: list[str] = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        if isinstance(body, BaseException):
            raise body
        status, content = body if isinstance(body, tuple) else (200, body)
        return httpx.Response(status, content=content, request=httpx.Request("GET", url))


_CACHE_DIR: list[Path] = []


@pytest.fixture(autouse=True)
def _no_network(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(httpx, "get", refuse)
    monkeypatch.setattr("requests.sessions.Session.request", refuse)
    _CACHE_DIR[:] = [tmp_path / "cache"]


def client(sdk=None, clock=None, settings=SETTINGS, api_key=API_KEY, totp_secret=TOTP_SECRET, cache_dir=None,
           **responses) -> GrowwData:
    if sdk is None:
        sdk = FakeSdk(clock, **{f"get_{name}" if name != "candles" else "get_historical_candles": value
                                for name, value in responses.items()})
    clock = sdk.clock
    return GrowwData(SecretStr(api_key), SecretStr(totp_secret), cache_dir or _CACHE_DIR[0], clock, settings,
                     sdk=sdk, sleep=Sleeper(clock))


# --- quotes -----------------------------------------------------------------------------------------------------


def test_quote_takes_best_prices_from_depth_not_the_empty_fields():
    q = client(quote={"last_price": 140.55, "bid_price": None, "offer_price": None,
        "depth": {"buy": [{"price": 140.2, "quantity": 3185}], "sell": [{"price": 140.55, "quantity": 390}]},
        "open_interest": 153073.0, "volume": 1971950, "last_trade_time": 1795764883}).quote("NIFTY26D0125700CE")
    assert (q.bid, q.ask) == (140.2, 140.55)
    assert q.last_trade_time == datetime(2026, 11, 27, 7, 34, 43, tzinfo=timezone.utc)  # seconds, not milliseconds


def test_a_quote_carries_every_field_and_the_time_it_arrived():
    q = client(quote=QUOTE).quote("NIFTY26D0125700CE")

    assert q == Quote(symbol="NIFTY26D0125700CE", last_price=140.55, bid=140.2, ask=140.55, bid_qty=3185.0,
                      ask_qty=390.0, open_interest=153073.0, volume=1971950.0,
                      last_trade_time=datetime(2026, 11, 27, 7, 34, 43, tzinfo=timezone.utc), received_at=START)
    with pytest.raises(FrozenInstanceError):
        q.bid = 1.0


@pytest.mark.parametrize("depth", [{}, {"buy": [], "sell": []}, {"buy": [{"price": 0, "quantity": 0}]}, None])
def test_missing_or_zero_depth_gives_none_never_zero(depth):
    q = client(quote={**QUOTE, "depth": depth}).quote("NIFTY26D0125700CE")

    assert q.bid is None and q.ask is None
    assert q.bid_qty is None and q.ask_qty is None


@pytest.mark.parametrize("price", [0, -140.2, math.nan, math.inf, None])
def test_a_price_that_is_not_a_positive_number_is_none(price):
    level = {"price": price, "quantity": 10}
    q = client(quote={**QUOTE, "last_price": price, "depth": {"buy": [level], "sell": [level]}}).quote("X")

    assert (q.last_price, q.bid, q.ask) == (None, None, None)


def test_a_zero_best_price_is_not_replaced_by_the_next_level():
    depth = {"buy": [{"price": 0, "quantity": 0}, {"price": 139.0, "quantity": 65}], "sell": []}

    assert client(quote={**QUOTE, "depth": depth}).quote("X").bid is None


@pytest.mark.parametrize("value", [0, 0.0, None, -1, math.nan, math.inf])
def test_volume_and_open_interest_that_are_not_positive_are_none(value):
    q = client(quote={**QUOTE, "open_interest": value, "volume": value}).quote("X")

    assert (q.open_interest, q.volume) == (None, None)


def test_missing_volume_and_open_interest_are_none():
    q = client(quote={"last_price": 140.55, "depth": QUOTE["depth"]}).quote("X")

    assert (q.open_interest, q.volume) == (None, None)


def test_last_trade_time_in_milliseconds_is_also_understood():
    q = client(quote={**QUOTE, "last_trade_time": 1795764883000}).quote("X")

    assert q.last_trade_time == datetime(2026, 11, 27, 7, 34, 43, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", [None, 0, -5, math.nan])
def test_no_last_trade_time_is_none(value):
    assert client(quote={**QUOTE, "last_trade_time": value}).quote("X").last_trade_time is None


@pytest.mark.parametrize("payload", [
    None, [], "FAILURE", {}, {"last_price": 140.55}, {"depth": {}},
    {**QUOTE, "last_price": "140.55"}, {**QUOTE, "last_price": True}, {**QUOTE, "last_price": 10 ** 400},
    {**QUOTE, "depth": []}, {**QUOTE, "depth": {"buy": {"price": 1}}}, {**QUOTE, "depth": {"buy": [140.2]}},
    {**QUOTE, "depth": {"sell": [{"price": 1.0, "quantity": "many"}]}}, {**QUOTE, "volume": {}},
    {**QUOTE, "last_trade_time": "2026-11-27"}, {**QUOTE, "last_trade_time": 10 ** 30},
])
def test_a_quote_of_an_unexpected_shape_is_a_data_error(payload):
    with pytest.raises(DataError, match="quote"):
        client(quote=payload).quote("X")


# --- instrument list --------------------------------------------------------------------------------------------


def test_contracts_come_from_expiry_date_and_strike_price_columns(monkeypatch):
    download = Download()
    monkeypatch.setattr(httpx, "get", download)

    contracts = client().contracts(date(2026, 11, 27))

    assert contracts == [
        Contract("NIFTY26D0125700CE", "CE", 25700.0, date(2026, 12, 1), 65, 0.05),
        Contract("NIFTY26D0125700PE", "PE", 25700.0, date(2026, 12, 1), 65, 0.05),
        Contract("NIFTY26D0825800CE", "CE", 25800.0, date(2026, 12, 8), 65, 0.05),
    ]  # no BANKNIFTY, no future, no equity, no other exchange, nothing expired before the day
    assert download.urls == [GrowwAPI.INSTRUMENT_CSV_URL]


def test_a_contract_expiring_on_the_day_is_listed(monkeypatch):
    monkeypatch.setattr(httpx, "get", Download())

    assert [c.symbol for c in client().contracts(date(2026, 12, 8))] == ["NIFTY26D0825800CE"]


def test_the_instrument_list_is_downloaded_once_a_day(monkeypatch, tmp_path):
    download = Download()
    monkeypatch.setattr(httpx, "get", download)
    sdk = FakeSdk()
    data = client(sdk)

    data.contracts(date(2026, 11, 27))
    data.contracts(date(2026, 11, 27))
    data.contracts(date(2026, 12, 2))
    restarted = client(sdk).contracts(date(2026, 11, 27))

    assert len(download.urls) == 1 and len(restarted) == 3
    cache = tmp_path / "cache"
    assert [p.name for p in cache.iterdir()] == ["instruments-2026-11-27.csv"]
    assert (cache / "instruments-2026-11-27.csv").read_bytes() == INSTRUMENTS
    assert sdk.requests == []  # the download is not an API request and needs no login

    sdk.clock.set(ist(28, 9, 15))
    data.contracts(date(2026, 11, 28))

    assert len(download.urls) == 2
    assert (cache / "instruments-2026-11-28.csv").exists()


def test_the_file_is_named_for_the_india_date(monkeypatch, tmp_path):
    monkeypatch.setattr(httpx, "get", Download())
    clock = ControlledClock(datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc))  # 01:30 on the 28th in India

    client(clock=clock).contracts(date(2026, 11, 28))

    assert (tmp_path / "cache" / "instruments-2026-11-28.csv").exists()


@pytest.mark.parametrize("bad", [
    (503, b"unavailable"),
    httpx.ConnectError("no route"),
    b"<html>maintenance</html>",
    b"",
    b"\xff\xfe\x00garbage",
    _csv(),  # header only
    _csv(_row("NIFTY26D0125700CE", "CE", strike="")),
    _csv(_row("NIFTY26D0125700CE", "CE", strike="nan")),
    _csv(_row("NIFTY26D0125700CE", "CE", expiry="01-12-2026")),
    _csv(_row("NIFTY26D0125700CE", "CE", lot="0")),
    _csv(_row("NIFTY26D0125700CE", "CE", tick="-0.05")),
    _csv(_row("", "CE")),
    CSV_COLUMNS.encode() + b"\nNSE,1,NIFTY26D0125700CE",
])
def test_a_bad_download_is_a_data_error_and_is_not_kept(monkeypatch, tmp_path, bad):
    download = Download(bad, INSTRUMENTS)
    monkeypatch.setattr(httpx, "get", download)
    data = client()

    with pytest.raises(DataError, match="instrument list"):
        data.contracts(date(2026, 11, 27))
    assert not list((tmp_path / "cache").glob("*"))

    assert len(data.contracts(date(2026, 11, 27))) == 3  # the next try downloads again
    assert len(download.urls) == 2


def test_an_unreadable_cache_is_a_data_error(monkeypatch, tmp_path):
    (tmp_path / "cache" / "instruments-2026-11-27.csv").mkdir(parents=True)

    with pytest.raises(DataError, match="instrument list"):
        client().contracts(date(2026, 11, 27))


# --- index and candles ------------------------------------------------------------------------------------------


def test_index_price_asks_for_the_nifty_index():
    sdk = FakeSdk()

    assert client(sdk).index_price() == 25691.2

    name, kwargs = sdk.calls[-1]
    assert name == "get_ltp"
    assert kwargs.pop("timeout") > 0
    assert kwargs == {"exchange_trading_symbols": "NSE_NIFTY", "segment": GrowwAPI.SEGMENT_CASH}


@pytest.mark.parametrize("payload", [
    {}, None, [], {"NSE_NIFTY": 0}, {"NSE_NIFTY": -1}, {"NSE_NIFTY": None}, {"NSE_NIFTY": math.nan},
    {"NSE_NIFTY": "25691.2"}, {"NSE_BANKNIFTY": 58000.0},
])
def test_no_usable_index_price_is_a_data_error(payload):
    with pytest.raises(DataError, match="index price"):
        client(ltp=payload).index_price()


def test_candles_are_asked_in_india_time_and_returned_in_utc_oldest_first():
    sdk = FakeSdk()

    candles = client(sdk).candles_5m(ist(26, 9, 15), ist(27, 9, 25, 30))

    assert candles == [
        Candle(ist(27, 9, 15), 25600.0, 25655.0, 25590.0, 25650.0),
        Candle(ist(27, 9, 20), 25650.0, 25670.5, 25640.0, 25660.0),
    ]
    assert candles[0].start.utcoffset() == timedelta(0)
    name, kwargs = sdk.calls[-1]
    assert name == "get_historical_candles"
    assert kwargs.pop("timeout") > 0
    assert kwargs == {
        "exchange": "NSE", "segment": GrowwAPI.SEGMENT_CASH, "groww_symbol": "NSE-NIFTY",
        "start_time": "2026-11-26 09:15:00", "end_time": "2026-11-27 09:25:30",
        "candle_interval": GrowwAPI.CANDLE_INTERVAL_MIN_5,
    }


def test_no_candles_is_an_empty_list():
    assert client(candles={"candles": []}).candles_5m(ist(27, 9, 15), ist(27, 9, 20)) == []


def test_candle_times_must_be_aware():
    sdk = FakeSdk()

    with pytest.raises(ValueError, match="timezone"):
        client(sdk).candles_5m(datetime(2026, 11, 27, 9, 15), ist(27, 9, 20))
    assert sdk.requests == []


@pytest.mark.parametrize("payload", [
    None, {}, {"candles": None}, {"candles": {}}, {"candles": [None]}, {"candles": ["2026-11-27T09:15:00"]},
    {"candles": [["2026-11-27T09:15:00", 1.0, 2.0, 0.5]]},
    {"candles": [[1795764883, 1.0, 2.0, 0.5, 1.5, 0, None]]},
    {"candles": [["yesterday", 1.0, 2.0, 0.5, 1.5, 0, None]]},
    {"candles": [["2026-11-27T09:15:00", 1.0, 2.0, 0, 1.5, 0, None]]},
    {"candles": [["2026-11-27T09:15:00", 1.0, None, 0.5, 1.5, 0, None]]},
    {"candles": [["2026-11-27T09:15:00", 1.0, 2.0, 0.5, math.nan, 0, None]]},
    {"candles": [["2026-11-27T09:15:00", "1.0", 2.0, 0.5, 1.5, 0, None]]},
])
def test_candles_of_an_unexpected_shape_are_a_data_error(payload):
    with pytest.raises(DataError, match="candles"):
        client(candles=payload).candles_5m(ist(27, 9, 15), ist(27, 9, 20))


# --- option chain -----------------------------------------------------------------------------------------------


def test_strikes_map_each_strike_and_kind_to_its_symbol():
    sdk = FakeSdk()

    assert client(sdk).strikes(EXPIRY) == {
        25700.0: {"CE": "NIFTY26D0125700CE", "PE": "NIFTY26D0125700PE"},
        25750.0: {"CE": "NIFTY26D0125750CE"},
    }
    name, kwargs = sdk.calls[-1]
    assert name == "get_option_chain"
    assert kwargs.pop("timeout") > 0
    assert kwargs == {"exchange": "NSE", "underlying": "NIFTY", "expiry_date": "2026-12-01"}


def test_greeks_are_keyed_by_symbol():
    greeks = client().greeks(EXPIRY)

    assert set(greeks) == {"NIFTY26D0125700CE", "NIFTY26D0125700PE", "NIFTY26D0125750CE"}
    assert greeks["NIFTY26D0125700CE"] == {
        "delta": 0.4707, "gamma": 0.001, "theta": -18.9446, "vega": 10.821, "rho": 1.3398, "iv": 14.3584,
    }
    assert greeks["NIFTY26D0125700PE"]["delta"] == -0.5293


def test_chain_prices_are_never_exposed():
    priced = {**_leg("NIFTY26D0125700CE", 0.47), "ltp": 111.0, "open_interest": 222.0, "volume": 333.0}
    priced["greeks"] = {**priced["greeks"], "ltp": 111.0, "open_interest": 222.0, "volume": 333.0}
    data = client(option_chain={"underlying_ltp": 25691.25, "strikes": {"25700": {"CE": priced}}})

    strikes, greeks = data.strikes(EXPIRY), data.greeks(EXPIRY)

    assert strikes == {25700.0: {"CE": "NIFTY26D0125700CE"}}
    assert set(greeks["NIFTY26D0125700CE"]) == {"delta", "gamma", "theta", "vega", "rho", "iv"}
    assert not re.search(r"ltp|open_interest|volume|111|222|333|25691", repr((strikes, greeks)))


def test_a_missing_greek_is_none_and_a_leg_without_greeks_has_no_entry():
    chain = {"strikes": {"25700": {
        "CE": {"trading_symbol": "A", "greeks": {"delta": math.nan, "iv": 0}},
        "PE": {"trading_symbol": "B", "greeks": None},
    }}}
    data = client(option_chain=chain)

    assert data.greeks(EXPIRY) == {"A": {"delta": None, "gamma": None, "theta": None, "vega": None, "rho": None,
                                         "iv": 0.0}}
    assert data.strikes(EXPIRY) == {25700.0: {"CE": "A", "PE": "B"}}


def test_strikes_and_greeks_share_one_request_for_a_few_seconds():
    sdk = FakeSdk()
    data = client(sdk)

    data.strikes(EXPIRY)
    sdk.clock.advance(timedelta(seconds=4))
    data.greeks(EXPIRY)
    assert sdk.count("get_option_chain") == 1

    data.greeks(date(2026, 12, 8))
    assert sdk.count("get_option_chain") == 2

    sdk.clock.advance(timedelta(seconds=SETTINGS.cycle_seconds - 4))  # the next cycle
    data.strikes(EXPIRY)
    assert sdk.count("get_option_chain") == 3


def test_changing_a_returned_chain_does_not_change_the_cached_one():
    data = client()

    data.strikes(EXPIRY)[25700.0].clear()
    data.greeks(EXPIRY)["NIFTY26D0125700CE"]["delta"] = 9.0

    assert data.strikes(EXPIRY)[25700.0]["CE"] == "NIFTY26D0125700CE"
    assert data.greeks(EXPIRY)["NIFTY26D0125700CE"]["delta"] == 0.4707


@pytest.mark.parametrize("payload", [
    None, {}, {"strikes": None}, {"strikes": []}, {"strikes": {"atm": {}}}, {"strikes": {"0": {}}},
    {"strikes": {"nan": {}}}, {"strikes": {"25700": None}}, {"strikes": {"25700": {"CE": None}}},
    {"strikes": {"25700": {"CE": {}}}}, {"strikes": {"25700": {"CE": {"trading_symbol": ""}}}},
    {"strikes": {"25700": {"CE": {"trading_symbol": 5}}}},
    {"strikes": {"25700": {"CE": {"trading_symbol": "A", "greeks": []}}}},
    {"strikes": {"25700": {"CE": {"trading_symbol": "A", "greeks": {"delta": "0.4"}}}}},
])
def test_a_chain_of_an_unexpected_shape_is_a_data_error_and_is_not_cached(payload):
    sdk = FakeSdk(get_option_chain=payload)
    data = client(sdk)

    with pytest.raises(DataError, match="option chain"):
        data.strikes(EXPIRY)
    sdk.responses["get_option_chain"] = CHAIN
    assert 25700.0 in data.strikes(EXPIRY)


# --- login ------------------------------------------------------------------------------------------------------


def test_it_logs_in_with_the_key_and_a_one_time_code():
    sdk = FakeSdk()

    client(sdk).index_price()

    assert [name for name, _ in sdk.requests] == ["get_access_token", "get_ltp"]
    login = sdk.calls[0][1]
    assert login["api_key"] == API_KEY and login["secret"] is None
    assert pyotp.TOTP(TOTP_SECRET).verify(login["totp"], valid_window=1)
    assert sdk.built == [TOKEN]


def test_building_the_default_sdk_sends_nothing_and_leaves_the_console_alone(monkeypatch):
    sent = []
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: sent.append(args))
    monkeypatch.setattr(sys, "stdout", sys.stdout)  # put back afterwards whatever the SDK does to them
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    default = inspect.signature(GrowwData).parameters["sdk"].default
    before = sys.stdout, sys.stderr

    built = [default(TOKEN) for _ in range(5)]

    assert all(isinstance(api, GrowwAPI) and api.token == TOKEN for api in built)
    assert sent == []
    assert sys.stdout is before[0] and sys.stderr is before[1]


def test_every_call_fits_the_signature_of_the_installed_sdk():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()
    data.candles_5m(ist(27, 9, 15), ist(27, 9, 20))
    data.strikes(EXPIRY)
    data.quote("X")

    for name, kwargs in sdk.calls:
        if name == "get_access_token":
            inspect.signature(GrowwAPI.get_access_token).bind(**kwargs)
        else:
            inspect.signature(getattr(GrowwAPI, name)).bind(None, **kwargs)  # None stands in for self
    inspect.signature(GrowwAPI).bind(sdk.built[0])
    assert {name for name, _ in sdk.calls} == {
        "get_access_token", "get_ltp", "get_historical_candles", "get_option_chain", "get_quote",
    }


def test_it_logs_in_again_after_the_six_am_reset():
    sdk = FakeSdk()
    data = client(sdk)

    data.index_price()
    sdk.clock.set(ist(27, 15, 30))
    data.index_price()
    assert sdk.count("get_access_token") == 1

    sdk.clock.set(ist(28, 9, 15))
    data.index_price()
    assert sdk.count("get_access_token") == 2


def test_the_reset_is_at_six_india_time():
    sdk = FakeSdk(ControlledClock(ist(27, 5, 0)))
    data = client(sdk)

    data.index_price()
    sdk.clock.set(ist(27, 5, 59, 59))
    data.index_price()
    assert sdk.count("get_access_token") == 1

    sdk.clock.set(ist(27, 6, 0))
    data.index_price()
    assert sdk.count("get_access_token") == 2

    sdk.clock.set(ist(28, 5, 59, 59))
    data.index_price()
    assert sdk.count("get_access_token") == 2


@pytest.mark.parametrize("refusal", [
    GrowwAPIException(msg="Access forbidden for this request.", code="GA005"),
    GrowwAPIException(msg="Access forbidden for this request.", code="403"),
    GrowwAPIAuthenticationException(),
    GrowwAPIAuthorisationException(),
])
def test_a_refused_call_logs_in_once_more_then_raises(refusal):
    sdk = FakeSdk(get_ltp=refusal)

    with pytest.raises(DataError, match="index price"):
        client(sdk).index_price()

    assert sdk.count("get_access_token") == 2
    assert sdk.count("get_ltp") == 2


def test_a_call_that_works_after_the_new_login_returns_its_answer():
    sdk = FakeSdk()
    sdk.failures["get_ltp"] = [GrowwAPIAuthenticationException()]

    assert client(sdk).index_price() == 25691.2
    assert sdk.count("get_access_token") == 2


def test_calls_that_stay_refused_do_not_keep_logging_in():
    sdk = FakeSdk(get_quote=GrowwAPIException(msg="Access forbidden for this request.", code="403"))
    data = client(sdk)

    for _ in range(5):
        with pytest.raises(DataError):
            data.quote("X")
    assert sdk.count("get_access_token") == 2
    assert sdk.count("get_quote") == 6

    sdk.clock.advance(timedelta(seconds=SETTINGS.cycle_seconds))
    with pytest.raises(DataError):
        data.quote("X")
    assert sdk.count("get_access_token") == 3


@pytest.mark.parametrize("error", [
    GrowwAPIRateLimitException(),
    GrowwAPIException(msg="Unable to serve request currently", code="GA003"),
    ConnectionError("connection reset"),
    ValueError("not json"),
    KeyError("error"),
])
def test_any_other_failure_is_a_data_error_without_a_new_login(error):
    sdk = FakeSdk(get_ltp=error)

    with pytest.raises(DataError, match=type(error).__name__):
        client(sdk).index_price()

    assert sdk.count("get_access_token") == 1
    assert sdk.count("get_ltp") == 1


def test_a_failed_login_is_a_data_error_and_is_tried_again_after_the_gap():
    sdk = FakeSdk()
    sdk.failures["get_access_token"] = [GrowwAPIAuthorisationException()]
    data = client(sdk)

    with pytest.raises(DataError, match="login"):
        data.index_price()
    assert sdk.count("get_access_token") == 1 and sdk.count("get_ltp") == 0

    sdk.clock.advance(timedelta(seconds=5))
    assert data.index_price() == 25691.2


def _fails(data: GrowwData) -> str:
    with pytest.raises(DataError) as failed:
        data.index_price()
    return str(failed.value)


def test_inside_the_gap_the_same_error_comes_back_and_nothing_is_sent():
    sdk = FakeSdk()
    sdk.failures["get_access_token"] = [GrowwAPIRateLimitException()]
    data = client(sdk)

    first = _fails(data)
    sdk.clock.advance(timedelta(seconds=4.9))
    for call in (data.index_price, lambda: data.quote("X"), lambda: data.strikes(EXPIRY),
                 lambda: data.candles_5m(ist(27, 9, 15), ist(27, 9, 20))):
        with pytest.raises(DataError) as failed:
            call()
        assert str(failed.value) == first

    assert [name for name, _ in sdk.requests] == ["get_access_token"]


def test_calls_during_an_outage_send_a_bounded_number_of_logins():
    sdk = FakeSdk()
    sdk.failures["get_access_token"] = [ConnectionError("down") for _ in range(1000)]
    data = client(sdk)

    for _ in range(600):  # five minutes, two calls a second
        _fails(data)
        sdk.clock.advance(timedelta(seconds=0.5))

    sent_after = [(moment - START).total_seconds() for _, moment in sdk.requests]
    assert sent_after == [0, 5, 15, 35, 75, 135, 195, 255]  # the gap doubles from 5 s up to 60 s
    assert sdk.count("get_access_token") == 8


def test_a_login_that_works_resets_the_gap():
    sdk = FakeSdk()
    sdk.failures["get_access_token"] = [ConnectionError("down"), ConnectionError("down")]
    data = client(sdk)
    _fails(data)
    sdk.clock.advance(timedelta(seconds=5))
    _fails(data)
    sdk.clock.advance(timedelta(seconds=10))
    data.index_price()

    sdk.clock.set(ist(28, 9, 15))
    sdk.failures["get_access_token"] = [ConnectionError("down")]
    _fails(data)
    sdk.clock.advance(timedelta(seconds=5))

    assert data.index_price() == 25691.2
    assert sdk.count("get_access_token") == 5


def test_a_failed_new_login_after_a_refusal_keeps_the_working_session():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()
    sdk.responses["get_quote"] = GrowwAPIException(msg="Access forbidden for this request.", code="403")
    sdk.failures["get_access_token"] = [ConnectionError("down")]

    with pytest.raises(DataError, match="login"):
        data.quote("X")

    assert data.index_price() == 25691.2  # straight away, on the session that was already there
    with pytest.raises(DataError, match="quote X"):
        data.quote("X")
    assert sdk.count("get_access_token") == 2


def test_a_refused_call_inside_the_login_gap_sends_no_login():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()
    sdk.clock.set(ist(28, 5, 59, 59))
    sdk.responses["get_quote"] = GrowwAPIAuthenticationException()
    sdk.failures["get_access_token"] = [ConnectionError("down")]
    with pytest.raises(DataError, match="login"):
        data.quote("X")
    sdk.clock.advance(timedelta(seconds=1))  # 06:00: the old session is over, and the gap still runs

    assert "down" in _fails(data)

    assert sdk.count("get_access_token") == 2 and sdk.count("get_ltp") == 1


def test_a_failed_new_login_after_the_reset_does_not_use_the_old_session():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()
    sdk.clock.set(ist(28, 9, 15))
    sdk.failures["get_access_token"] = [ConnectionError("down")]

    with pytest.raises(DataError, match="login"):
        data.index_price()
    with pytest.raises(DataError, match="login"):
        data.index_price()

    assert sdk.count("get_ltp") == 1


@pytest.mark.parametrize("token", [None, "", {"token": TOKEN}])
def test_a_login_answer_without_a_token_is_a_data_error(token):
    sdk = FakeSdk()
    sdk.token = token

    with pytest.raises(DataError, match="login"):
        client(sdk).index_price()
    assert sdk.built == []


def test_a_totp_secret_that_cannot_be_used_is_a_data_error():
    with pytest.raises(DataError, match="login") as failed:
        client(totp_secret="not base32 !!!").index_price()

    assert "not base32 !!!" not in str(failed.value)


# --- secrets ----------------------------------------------------------------------------------------------------


def _everything_shown(error: BaseException) -> str:
    return str(error) + repr(error) + "".join(traceback.format_exception(error))


def _assert_scrubbed(error: DataError, *secrets: str) -> None:
    shown = _everything_shown(error)
    for secret in secrets:
        assert secret not in shown
    assert "***" in str(error)
    # nothing hangs on to the original, which carries the secret
    assert error.__cause__ is None and error.__context__ is None


def test_errors_never_contain_a_key_or_token():
    message = f"rejected key={API_KEY} secret={TOTP_SECRET} token={TOKEN}"
    sdk = FakeSdk(get_ltp=GrowwAPIException(msg=message, code="500"))

    with pytest.raises(DataError) as failed:
        client(sdk).index_price()

    _assert_scrubbed(failed.value, API_KEY, TOTP_SECRET, TOKEN)
    assert "rejected key=" in str(failed.value)  # the rest of the text is kept


def test_login_errors_never_contain_the_key_the_secret_or_the_code():
    sdk = FakeSdk()
    sent = []

    def refuse(api_key, totp=None, secret=None):
        sent.append(totp)
        raise RuntimeError(f"401 headers={{'Authorization': 'Bearer {api_key}'}} totp={totp} seed={TOTP_SECRET}")

    sdk.get_access_token = refuse

    with pytest.raises(DataError) as failed:
        client(sdk).index_price()

    _assert_scrubbed(failed.value, API_KEY, TOTP_SECRET, sent[0])


def test_an_error_building_the_sdk_object_does_not_show_the_token():
    class Broken(FakeSdk):
        def __call__(self, token):
            raise RuntimeError(f"bad token {token}")

    with pytest.raises(DataError) as failed:
        client(Broken()).index_price()

    _assert_scrubbed(failed.value, TOKEN)


def test_a_token_from_an_earlier_login_is_still_removed():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()
    sdk.clock.set(ist(28, 9, 15))
    sdk.token = "second-access-token-9876543210"
    sdk.responses["get_ltp"] = RuntimeError(f"old {TOKEN} new second-access-token-9876543210")

    with pytest.raises(DataError) as failed:
        data.index_price()

    _assert_scrubbed(failed.value, TOKEN, "second-access-token-9876543210")


@pytest.mark.parametrize("text, secret", [
    ("Invalid header value b'Bearer someone-elses-token\\n'", "someone-elses-token"),
    ("Authorization: bearer abc.DEF-123_456", "abc.DEF-123_456"),
    ("body eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjF9.dW5rbm93bi1zaWc rejected", "dW5rbm93bi1zaWc"),
])
def test_anything_that_looks_like_a_token_is_removed(text, secret):
    with pytest.raises(DataError) as failed:
        client(FakeSdk(get_ltp=RuntimeError(text))).index_price()

    _assert_scrubbed(failed.value, secret)


def test_a_key_with_stray_whitespace_is_sent_clean_and_removed_from_errors():
    sdk = FakeSdk(get_ltp=RuntimeError(f"key {API_KEY} secret {TOTP_SECRET}"))

    with pytest.raises(DataError) as failed:
        client(sdk, api_key=f"  {API_KEY}\n", totp_secret=f"{TOTP_SECRET}\n").index_price()

    assert sdk.calls[0][1]["api_key"] == API_KEY
    _assert_scrubbed(failed.value, API_KEY, TOTP_SECRET)


@pytest.mark.parametrize("bad", [
    None, ["2026-11-27T09:25:00", 1.0, 2.0, 0, 1.5, 0, None], ["2026-11-27T09:25:00", "1.0", 2.0, 0.5, 1.5],
    ["yesterday", 1.0, 2.0, 0.5, 1.5, 0, None], [f"Bearer {TOKEN}", 1.0, 2.0, 0.5, 1.5, 0, None],
])
def test_one_malformed_candle_is_skipped_and_counted_and_the_rest_are_kept(bad):
    answer = {"candles": [*CANDLES["candles"], bad]}

    candles = client(candles=answer).candles_5m(ist(26, 9, 15), ist(27, 9, 30))

    assert [candle.close for candle in candles] == [25650.0, 25660.0]
    assert candles.skipped == 1 and candles.problem.startswith("candle failed:") and TOKEN not in candles.problem


def test_a_malformed_candle_is_reported_in_the_snapshots_errors():
    from app.signals.models import CandleList
    from app.signals.snapshot import take_snapshot
    from tests.signals.test_cycle import BREAKOUT, market

    data = market(BREAKOUT)
    good = data.candles_5m
    data.candles_5m = lambda start, end: CandleList(good(start, end), 2, "candle failed: ValueError: bad")

    snap = take_snapshot(data, lambda: BREAKOUT, SETTINGS)

    assert "candles: 2 malformed bar(s) skipped, first: candle failed: ValueError: bad" in snap.errors
    assert snap.candles == take_snapshot(market(BREAKOUT), lambda: BREAKOUT, SETTINGS).candles


def test_a_secret_echoed_in_an_answer_does_not_reach_the_error_text():
    echoed = {"candles": [[f"Bearer {TOKEN}", 1.0, 2.0, 0.5, 1.5, 0, None]]}

    with pytest.raises(DataError, match="candles") as failed:
        client(candles=echoed).candles_5m(ist(27, 9, 15), ist(27, 9, 20))

    assert TOKEN not in _everything_shown(failed.value)


def test_a_long_error_text_is_cut_after_the_secrets_are_removed():
    text = "x" * 280 + TOKEN + "y" * 5000

    with pytest.raises(DataError) as failed:
        client(FakeSdk(get_ltp=RuntimeError(text))).index_price()

    assert len(str(failed.value)) <= 300
    assert "fake-access" not in str(failed.value)


def test_download_errors_are_scrubbed(monkeypatch):
    monkeypatch.setattr(httpx, "get", Download(httpx.ConnectError(f"proxy said Bearer {TOKEN}")))

    with pytest.raises(DataError) as failed:
        client().contracts(date(2026, 11, 27))

    _assert_scrubbed(failed.value, TOKEN)


def test_the_client_shows_no_secret_and_not_the_sdk():
    sdk = FakeSdk()
    data = client(sdk)
    data.index_price()

    shown = repr(data) + str(data) + repr(vars(data))

    for secret in (API_KEY, TOTP_SECRET, TOKEN, sdk.calls[0][1]["totp"]):
        assert secret not in shown
    assert "Fake" not in repr(data)
    assert [name for name in vars(data) if not name.startswith("_")] == []
    assert sorted(name for name in dir(data) if not name.startswith("_")) == [
        "candles_5m", "contracts", "greeks", "index_price", "quote", "strikes",
    ]


# --- throttle ---------------------------------------------------------------------------------------------------


def _spacing_holds(times: list, limit: int, window: timedelta) -> bool:
    """No ``limit + 1`` requests inside any window."""
    return all(later - earlier >= window for earlier, later in zip(times, times[limit:]))


def test_the_throttle_holds_both_limits():
    sdk = FakeSdk()
    sleeper = Sleeper(sdk.clock)
    data = GrowwData(SecretStr(API_KEY), SecretStr(TOTP_SECRET), _CACHE_DIR[0], sdk.clock, SETTINGS, sdk=sdk,
                     sleep=sleeper)

    for _ in range(7):  # with the login request, 8 requests
        data.index_price()
    assert len(sdk.requests) == 8 and sleeper.waits == []

    data.index_price()  # the 9th request in a second waits
    assert sleeper.waits == [1.0]

    while len(sdk.requests) < 240:
        data.index_price()
    assert sdk.clock() - START < timedelta(seconds=60)

    data.index_price()  # the 241st in a minute waits until the first is a minute old
    assert sdk.requests[240][1] == START + timedelta(seconds=60)

    while len(sdk.requests) < 600:
        data.index_price()
    times = [moment for _, moment in sdk.requests]
    assert _spacing_holds(times, 8, timedelta(seconds=1))
    assert _spacing_holds(times, 240, timedelta(seconds=60))


def test_settings_cannot_raise_the_limits():
    sdk = FakeSdk()
    data = client(sdk, settings=replace(SETTINGS, per_second=1000, per_minute=100000))

    for _ in range(300):
        data.index_price()

    times = [moment for _, moment in sdk.requests]
    assert _spacing_holds(times, 8, timedelta(seconds=1))
    assert _spacing_holds(times, 240, timedelta(seconds=60))


def test_lower_settings_are_obeyed():
    sdk = FakeSdk()
    data = client(sdk, settings=replace(SETTINGS, per_second=2, per_minute=5))

    for _ in range(10):
        data.index_price()

    times = [moment for _, moment in sdk.requests]
    assert _spacing_holds(times, 2, timedelta(seconds=1))
    assert _spacing_holds(times, 5, timedelta(seconds=60))


def test_logins_and_retries_count_against_the_limits():
    sdk = FakeSdk(get_ltp=GrowwAPIAuthenticationException())
    data = client(sdk, settings=replace(SETTINGS, per_second=3))

    with pytest.raises(DataError):
        data.index_price()

    assert [name for name, _ in sdk.requests] == ["get_access_token", "get_ltp"] * 2
    assert _spacing_holds([moment for _, moment in sdk.requests], 3, timedelta(seconds=1))


def test_a_clock_moved_back_does_not_stall_the_throttle():
    sdk = FakeSdk()
    moments = [START]
    sdk.clock = lambda: moments[0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        moments[0] += timedelta(seconds=seconds)

    data = GrowwData(SecretStr(API_KEY), SecretStr(TOTP_SECRET), _CACHE_DIR[0], sdk.clock, SETTINGS, sdk=sdk,
                     sleep=sleep)
    for _ in range(7):
        data.index_price()
    moments[0] -= timedelta(hours=1)

    data.index_price()

    assert sum(waits) <= 60


# --- the package ------------------------------------------------------------------------------------------------


def test_no_signals_file_references_an_order_method():
    names = ("place_order", "modify_order", "cancel_order", "smart_order")
    files = sorted((BACKEND / "app" / "signals").rglob("*.py"))

    assert {"groww_data.py", "models.py"} <= {path.name for path in files}
    assert [f"{path.name}: {name}" for path in files for name in names
            if name in path.read_text(encoding="utf-8")] == []


def test_importing_the_signals_modules_does_not_load_the_app_config():
    code = ("import sys, app.signals.groww_data, app.signals.models, app.signals.settings; "
            "sys.exit('app.config' in sys.modules)")

    assert subprocess.run([sys.executable, "-c", code], cwd=BACKEND).returncode == 0


# --- the fake ---------------------------------------------------------------------------------------------------


def test_fake_data_answers_from_plain_dicts():
    contract = Contract("A", "CE", 25700.0, EXPIRY, 65, 0.05)
    candle = Candle(ist(27, 9, 15), 1.0, 2.0, 0.5, 1.5)
    quote = Quote("A", 10.0, 9.9, 10.1, 65.0, 65.0, 5000.0, 500.0, START, START)
    data = FakeData(contracts=[contract], index_price=25691.2, candles=[candle],
                    strikes={EXPIRY: {25700.0: {"CE": "A"}}}, greeks={EXPIRY: {"A": {"delta": 0.4}}},
                    quotes={"A": quote, "B": DataError("quote B failed")})

    assert data.contracts(EXPIRY) == [contract] and data.contracts(date(2026, 12, 2)) == []
    assert data.index_price() == 25691.2
    assert data.candles_5m(ist(27, 9, 15), ist(27, 9, 20)) == [candle]
    assert data.candles_5m(ist(27, 9, 20), ist(27, 9, 25)) == []
    assert data.strikes(EXPIRY) == {25700.0: {"CE": "A"}}
    assert data.greeks(EXPIRY) == {"A": {"delta": 0.4}}
    assert data.quote("A") == quote
    for missing in ("B", "C"):
        with pytest.raises(DataError, match=missing):
            data.quote(missing)
    with pytest.raises(DataError):
        FakeData().index_price()
    with pytest.raises(DataError):
        data.strikes(date(2026, 12, 8))
