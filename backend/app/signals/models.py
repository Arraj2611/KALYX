"""Data types shared across the signal wing. Every ``datetime`` here is timezone-aware UTC."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Literal, Optional, Protocol

# The same shape as harness.clock.Clock, written out here because the app never imports the eval package.
Clock = Callable[[], datetime]  # always timezone-aware UTC

Kind = Literal["CE", "PE"]


class DataError(RuntimeError):
    """Market data could not be had or could not be understood. Its text never holds a key or a token."""


@dataclass(frozen=True)
class Candle:
    start: datetime
    open: float
    high: float
    low: float
    close: float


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
    """One contract as quoted. ``None`` means the value was not there: a missing price is never 0."""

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
