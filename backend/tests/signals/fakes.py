"""Fakes shared by the signal wing's tests."""

from __future__ import annotations

from datetime import date, datetime
from typing import Mapping, Optional, Sequence, Union

from app.signals.models import Candle, Contract, DataError, Quote


class FakeData:
    """``MarketData`` from plain dicts and lists; change the attributes to move the market.

    Anything not given raises ``DataError``, as does a quote given as an exception.
    """

    def __init__(
        self,
        contracts: Sequence[Contract] = (),
        index_price: Optional[float] = None,
        candles: Sequence[Candle] = (),
        strikes: Optional[Mapping[date, dict]] = None,
        greeks: Optional[Mapping[date, dict]] = None,
        quotes: Optional[Mapping[str, Union[Quote, Exception]]] = None,
    ) -> None:
        self.contract_list = list(contracts)
        self.index = index_price
        self.candle_list = list(candles)
        self.strikes_by_expiry = dict(strikes or {})
        self.greeks_by_expiry = dict(greeks or {})
        self.quotes = dict(quotes or {})

    def contracts(self, day: date) -> list[Contract]:
        return [contract for contract in self.contract_list if contract.expiry >= day]

    def index_price(self) -> float:
        if self.index is None:
            raise DataError("index price: none given")
        return self.index

    def candles_5m(self, start: datetime, end: datetime) -> list[Candle]:
        return sorted((c for c in self.candle_list if start <= c.start <= end), key=lambda c: c.start)

    def strikes(self, expiry: date) -> dict[float, dict[str, str]]:
        if expiry not in self.strikes_by_expiry:
            raise DataError(f"option chain: none given for {expiry}")
        return {strike: dict(symbols) for strike, symbols in self.strikes_by_expiry[expiry].items()}

    def greeks(self, expiry: date) -> dict[str, dict]:
        if expiry not in self.greeks_by_expiry:
            raise DataError(f"option chain: none given for {expiry}")
        return {symbol: dict(values) for symbol, values in self.greeks_by_expiry[expiry].items()}

    def quote(self, symbol: str) -> Quote:
        answer = self.quotes.get(symbol)
        if answer is None:
            raise DataError(f"quote {symbol}: none given")
        if isinstance(answer, Exception):
            raise answer
        return answer
