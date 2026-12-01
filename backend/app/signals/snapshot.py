"""One look at the market: take it, check it, keep it, read it back.

Everything the signal wing decides starts from a ``Snapshot``, so a stored day can be replayed.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from app.markets.calendar import MarketCalendar
from app.signals.models import Candle, Clock, Contract, DataError, MarketData, Quote, completed_candles
from app.signals.settings import SignalSettings
from harness.store import EventStore

_IST = ZoneInfo("Asia/Kolkata")
_KIND = "signal_snapshot"
_CANDLE_DAYS = 7  # calendar days of 5-minute candles, so the average has bars from earlier sessions
_QUOTE_FAILURES_BEFORE_GIVING_UP = 3  # in a row: then the data is down, and waiting on the rest stalls the cycle


@dataclass(frozen=True)
class Snapshot:
    """What was seen in one cycle. ``taken_at`` is when all of it was in hand; what could not be had is in
    ``errors`` and is otherwise empty (``index_price`` is ``None``). ``candles`` are those completed when they were
    asked for, which is before ``taken_at``; they may include some from outside the regular session."""

    taken_at: datetime
    index_price: Optional[float]
    candles: tuple[Candle, ...]
    expiry: date
    contracts: tuple[Contract, ...]  # those chosen for a quote, whether or not one came
    quotes: dict[str, Quote]
    greeks: dict[str, dict]
    errors: tuple[str, ...]


# --- taking -------------------------------------------------------------------------------------------------------


def take_snapshot(data: MarketData, clock: Clock, settings: SignalSettings) -> Snapshot:
    """The market now. Raises ``DataError`` only when there is no expiry to look at; any other part that cannot
    be read goes to ``errors``."""
    errors: list[str] = []
    now = clock()
    today = now.astimezone(_IST).date()
    listed = data.contracts(today)  # once: a failed instrument download is tried again on every call
    expiry = _nearest_expiry(listed, today, settings)

    index = None
    try:
        index = data.index_price()
    except DataError as error:
        errors.append(str(error))
    if index is not None and not index > 0:
        errors.append("index price: not above 0")
        index = None

    candles: list[Candle] = []
    first_day = datetime.combine(today - timedelta(days=_CANDLE_DAYS), time(0), tzinfo=_IST)
    asked = clock()  # the quotes that follow take a while: a candle forming now would look completed by taken_at
    try:
        fetched = data.candles_5m(first_day.astimezone(timezone.utc), asked)
    except DataError as error:
        errors.append(str(error))
    else:
        candles = completed_candles(fetched, asked, settings.candle_settle_seconds)
        skipped = getattr(fetched, "skipped", 0)  # bars of the answer that could not be read
        if skipped:
            errors.append(f"candles: {skipped} malformed bar(s) skipped, first: {getattr(fetched, 'problem', '')}")

    contracts: list[Contract] = []
    greeks: dict[str, dict] = {}
    if index is not None:
        by_symbol = {contract.symbol: contract for contract in listed if contract.expiry == expiry}
        contracts = _near_the_index(data, expiry, index, by_symbol, settings, errors)
    if contracts:
        try:  # straight after the strikes: both come from one option chain
            chain_greeks = data.greeks(expiry)
        except DataError as error:
            errors.append(str(error))
        else:
            greeks = {c.symbol: chain_greeks[c.symbol] for c in contracts if c.symbol in chain_greeks}

    quotes = _quotes(data, contracts, errors)
    return Snapshot(
        taken_at=clock().astimezone(timezone.utc),
        index_price=index,
        candles=tuple(candles),
        expiry=expiry,
        contracts=tuple(contracts),
        quotes=quotes,
        greeks=greeks,
        errors=tuple(errors),
    )


def _nearest_expiry(listed: list[Contract], today: date, settings: SignalSettings) -> date:
    """The nearest expiry that is not today and is at least the minimum number of calendar days away."""
    far_enough = [
        contract.expiry for contract in listed
        if contract.expiry > today and (contract.expiry - today).days >= settings.min_days_to_expiry
    ]
    if not far_enough:
        raise DataError(f"instrument list: no NIFTY expiry far enough after {today.isoformat()}")
    return min(far_enough)


def _near_the_index(
    data: MarketData,
    expiry: date,
    index: float,
    by_symbol: dict[str, Contract],
    settings: SignalSettings,
    errors: list[str],
) -> list[Contract]:
    """Calls and puts of the strikes each side of the index, and of a strike exactly at it."""
    try:
        chain = data.strikes(expiry)
    except DataError as error:
        errors.append(str(error))
        return []
    ordered = sorted(chain)
    each_side = settings.strikes_each_side
    below = [strike for strike in ordered if strike < index][-each_side:]
    at = [strike for strike in ordered if strike == index]
    above = [strike for strike in ordered if strike > index][:each_side]
    symbols = [chain[strike][kind] for strike in below + at + above for kind in ("CE", "PE") if kind in chain[strike]]
    if not symbols:
        errors.append(f"option chain: no strikes for {expiry.isoformat()}")
    unlisted = [symbol for symbol in symbols if symbol not in by_symbol]
    if unlisted:  # without the instrument list there is no lot size or tick
        errors.append(f"not in the instrument list: {', '.join(unlisted)}")
    return [by_symbol[symbol] for symbol in symbols if symbol in by_symbol]


def _quotes(data: MarketData, contracts: list[Contract], errors: list[str]) -> dict[str, Quote]:
    quotes: dict[str, Quote] = {}
    failed_in_a_row = 0
    for position, contract in enumerate(contracts, start=1):
        try:
            quotes[contract.symbol] = data.quote(contract.symbol)
        except DataError as error:
            errors.append(f"{contract.symbol}: {error}")
            failed_in_a_row += 1
        else:
            failed_in_a_row = 0
        remaining = len(contracts) - position
        if failed_in_a_row >= _QUOTE_FAILURES_BEFORE_GIVING_UP and remaining:
            errors.append(f"gave up after {failed_in_a_row} quote failures in a row: {remaining} not asked")
            break
    return quotes


# --- checking -----------------------------------------------------------------------------------------------------


def data_problems(snap: Snapshot, now: datetime, settings: SignalSettings, calendar: MarketCalendar) -> list[str]:
    """Why ``snap`` cannot, or can only partly, be decided on at ``now``.

    A code with a symbol after a colon removes that one contract. A code without one fails the whole cycle:
    ``market_closed``, ``index_missing``, ``no_candles``, and ``no_quotes`` when no usable contract is left.
    """
    problems = []
    if not calendar.is_open("NSE", now):
        problems.append("market_closed")
    if not _present(snap.index_price):
        problems.append("index_missing")
    if not snap.candles:
        problems.append("no_candles")
    for contract in snap.contracts:
        quote = snap.quotes.get(contract.symbol)
        if quote is not None:
            problems += [f"{code}:{contract.symbol}" for code in _quote_problems(quote, now, settings)]
    if not usable_contracts(snap, now, settings):
        problems.append("no_quotes")
    return problems


def usable_contracts(snap: Snapshot, now: datetime, settings: SignalSettings) -> list[tuple[Contract, Quote]]:
    """The contracts whose quote can be used at ``now``, in the snapshot's order."""
    pairs = ((contract, snap.quotes.get(contract.symbol)) for contract in snap.contracts)
    return [(c, quote) for c, quote in pairs if quote is not None and not _quote_problems(quote, now, settings)]


def _quote_problems(quote: Quote, now: datetime, settings: SignalSettings) -> list[str]:
    """``stale_quote``: no last price, no last trade time, or a trade too old. ``no_depth``: a side is empty."""
    problems = []
    traded = quote.last_trade_time
    if not _present(quote.last_price) or traded is None or now - traded > timedelta(seconds=settings.stale_seconds):
        problems.append("stale_quote")
    if not (_present(quote.bid) and _present(quote.ask)):
        problems.append("no_depth")
    return problems


def _present(price: Optional[float]) -> bool:
    return price is not None and price > 0


# --- keeping ------------------------------------------------------------------------------------------------------


def save_snapshot(events: EventStore, snap: Snapshot) -> str:
    """Store ``snap`` and return its key. It happened, and was first known, at ``taken_at``."""
    key = snap.taken_at.isoformat()
    payload = json.loads(json.dumps(asdict(snap), default=lambda moment: moment.isoformat()))
    events.add(_KIND, key, event_time=snap.taken_at, available_time=snap.taken_at, payload=payload)
    return key


def load_snapshot(events: EventStore, key: str) -> Snapshot:
    """The snapshot stored under ``key``. Raises ``KeyError`` if there is none."""
    item = events.latest(_KIND, datetime.fromisoformat(key), key_prefix=key)
    if item is None or item.key != key:
        raise KeyError(f"no snapshot {key}")
    return _from_payload(item.payload)


def previous_snapshot(events: EventStore, snap: Snapshot) -> Optional[Snapshot]:
    """The snapshot stored last before ``snap`` on the same India day, or ``None``."""
    item = events.latest(_KIND, snap.taken_at - timedelta(microseconds=1))
    if item is None:
        return None
    before = _from_payload(item.payload)
    same_day = before.taken_at.astimezone(_IST).date() == snap.taken_at.astimezone(_IST).date()
    return before if same_day and before.taken_at < snap.taken_at else None


def index_frozen(before: Optional[Snapshot], snap: Snapshot) -> bool:
    """Whether the index of ``snap`` is stuck: exactly the value of the snapshot before it while an option quoted in
    both traded again in between. When the options did not trade either, the market is quiet, not the index stuck."""
    if before is None or before.index_price is None or snap.index_price is None:
        return False
    if before.index_price != snap.index_price:
        return False
    for symbol, now in snap.quotes.items():
        then = before.quotes.get(symbol)
        if then is not None and then.last_trade_time is not None and now.last_trade_time is not None \
                and now.last_trade_time > then.last_trade_time:
            return True
    return False


def _from_payload(stored: dict) -> Snapshot:
    return Snapshot(
        taken_at=datetime.fromisoformat(stored["taken_at"]),
        index_price=stored["index_price"],
        candles=tuple(Candle(**{**c, "start": datetime.fromisoformat(c["start"])}) for c in stored["candles"]),
        expiry=date.fromisoformat(stored["expiry"]),
        contracts=tuple(
            Contract(**{**c, "expiry": date.fromisoformat(c["expiry"])}) for c in stored["contracts"]
        ),
        quotes={symbol: _stored_quote(values) for symbol, values in stored["quotes"].items()},
        greeks=stored["greeks"],
        errors=tuple(stored["errors"]),
    )


def _stored_quote(values: dict) -> Quote:
    traded = values["last_trade_time"]
    return Quote(**{
        **values,
        "last_trade_time": None if traded is None else datetime.fromisoformat(traded),
        "received_at": datetime.fromisoformat(values["received_at"]),
    })
