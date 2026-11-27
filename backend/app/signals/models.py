"""Data types shared across the signal wing. Every ``datetime`` here is timezone-aware UTC."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Iterable, Literal, Optional, Protocol
from zoneinfo import ZoneInfo

# The same shape as harness.clock.Clock, written out here because the app never imports the eval package.
Clock = Callable[[], datetime]  # always timezone-aware UTC

Kind = Literal["CE", "PE"]

CANDLE_LENGTH = timedelta(minutes=5)
SESSION_OPEN = time(9, 15)  # India time, as is the close
SESSION_CLOSE = time(15, 30)
_IST = ZoneInfo("Asia/Kolkata")


class DataError(RuntimeError):
    """Market data could not be had or could not be understood. Its text never holds a key or a token."""


@dataclass(frozen=True)
class Candle:
    start: datetime
    open: float
    high: float
    low: float
    close: float


class CandleList(list):
    """Candles as a source answered them, with how many of its bars could not be read and why the first could not.
    A plain list of candles works wherever this does."""

    def __init__(self, candles: Iterable[Candle] = (), skipped: int = 0, problem: str = "") -> None:
        super().__init__(candles)
        self.skipped = skipped
        self.problem = problem


def completed_candles(candles: Iterable[Candle], asked: datetime, settle_seconds: int) -> list[Candle]:
    """Those that had ended at least ``settle_seconds`` before ``asked``, the time they were asked for, in the order
    given. A candle fetched sooner may hold part values: the broker still changes it just after its end."""
    settled_after = CANDLE_LENGTH + timedelta(seconds=settle_seconds)
    return [candle for candle in candles if candle.start + settled_after <= asked]


def regular_session(candles: Iterable[Candle]) -> list[Candle]:
    """Those that start from 09:15 and before 15:30 India time, in the order given. The broker also sends pre-open
    and after-close candles for earlier sessions; no rule judges or averages them."""
    return [candle for candle in candles if SESSION_OPEN <= candle.start.astimezone(_IST).time() < SESSION_CLOSE]


@dataclass(frozen=True)
class Contract:
    symbol: str
    kind: Kind
    strike: float
    expiry: date
    lot_size: int
    tick: float


@dataclass(frozen=True)
class Quote:
    """One contract as quoted. ``None`` means the value was not there: no number here is ever 0."""

    symbol: str
    last_price: Optional[float]
    bid: Optional[float]  # best buy price in the depth
    ask: Optional[float]  # best sell price in the depth
    bid_qty: Optional[float]
    ask_qty: Optional[float]
    open_interest: Optional[float]
    volume: Optional[float]
    last_trade_time: Optional[datetime]
    received_at: datetime


class MarketData(Protocol):
    """What the signal wing reads from a market. Every method raises ``DataError`` when it cannot answer."""

    def contracts(self, day: date) -> list[Contract]:
        """The NIFTY option contracts that have not expired before ``day``."""

    def index_price(self) -> float:
        ...

    def candles_5m(self, start: datetime, end: datetime) -> list[Candle]:
        """Index candles of 5 minutes between two aware times, oldest first."""

    def strikes(self, expiry: date) -> dict[float, dict[str, str]]:
        """Strike, then "CE" or "PE", then the trading symbol."""

    def greeks(self, expiry: date) -> dict[str, dict]:
        """Trading symbol, then delta, gamma, theta, vega, rho and iv (each a number or ``None``)."""

    def quote(self, symbol: str) -> Quote:
        ...
