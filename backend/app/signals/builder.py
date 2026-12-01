"""From a snapshot and a proposal to a priced signal draft, and the risk check on it.

A person places real trades by hand from these numbers, so prices are worked out in decimal: binary floating point
puts some values a hair beside a tick, and rounding then moves the price by a whole tick. Both parts are pure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Literal, Optional, Union
from zoneinfo import ZoneInfo

from app.options.contracts import ChainRow, OptionContract, OptionQuote
from app.options.picker import PickRules, Rejection, pick_contract
from app.signals.models import Contract, Quote
from app.signals.proposer import Direction, Proposal
from app.signals.settings import SignalSettings
from app.signals.snapshot import Snapshot, usable_contracts

_IST = ZoneInfo("Asia/Kolkata")
_UNDERLYING, _EXCHANGE = "NIFTY", "NSE"
_LOTS = 1
_PAISA = Decimal("0.01")


@dataclass(frozen=True)
class Draft:
    """A signal before the risk check. Prices are per unit; ``premium_total`` and ``loss_at_stop`` are rupees for
    ``quantity`` units, before costs. ``invalidation`` is an index level; ``stop`` and ``target`` are premiums."""

    direction: Direction
    symbol: str
    expiry: date
    strike: float
    side: Literal["BUY"]  # the wing only buys; call or put follows from ``direction``
    limit: float
    stop: float
    target: float
    invalidation: float
    valid_until: datetime  # aware UTC, as is ``time_stop``
    time_stop: datetime
    lot_size: int
    quantity: int
    premium_total: float  # the most that can be lost
    loss_at_stop: float
    delta: float
    iv: float
    spread_pct: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RiskState:
    """What the risk check needs to know besides the draft."""

    kill_on: bool
    open_signal: bool
    owner_position_open: bool
    published_today: int
    alerts_ok: bool
    loss_today: float  # rupees lost, as a positive number


def build(snap: Snapshot, proposal: Proposal, now: datetime, settings: SignalSettings) -> Union[Draft, str]:
    """The draft for ``proposal`` at ``now`` (aware), or the reason there is none.

    The reason is ``already_invalid``, ``past_time_exit``, ``no_usable_contract``, ``stop_not_usable`` or the
    contract picker's rejection.
    """
    index = snap.index_price
    if index is None or _reached(proposal, index):
        return "already_invalid"
    time_exit = datetime.combine(now.astimezone(_IST).date(), settings.exit_at, tzinfo=_IST)
    horizon_days = (time_exit - now) / timedelta(days=1)
    if horizon_days <= 0:
        return "past_time_exit"

    quoted = {
        contract.symbol: (contract, quote)
        for contract, quote in usable_contracts(snap, now, settings)
        if None not in (quote.last_price, quote.open_interest, quote.volume)
    }
    if not quoted:
        return "no_usable_contract"
    chain = [_chain_row(contract, quote) for contract, quote in quoted.values()]
    pick = pick_contract(chain, proposal.direction, index, now, horizon_days, _rules(settings))
    if isinstance(pick, Rejection):
        return pick.reason

    contract = quoted[pick.contract.symbol][0]
    tick = _exact(contract.tick)
    limit = _to_tick(_exact(pick.entry_price), tick, ROUND_HALF_UP)
    stop = _to_tick(limit * (1 - _exact(settings.stop_pct)), tick, ROUND_FLOOR)
    if not 0 < stop < limit:
        return "stop_not_usable"
    target = _to_tick(limit + _exact(settings.target_r) * (limit - stop), tick, ROUND_HALF_UP)
    quantity = _LOTS * contract.lot_size

    return Draft(
        direction=proposal.direction,
        symbol=contract.symbol,
        expiry=contract.expiry,
        strike=contract.strike,
        side="BUY",
        limit=float(limit),
        stop=float(stop),
        target=float(target),
        invalidation=proposal.invalidation,
        valid_until=now.astimezone(timezone.utc) + timedelta(seconds=settings.valid_seconds),
        time_stop=time_exit.astimezone(timezone.utc),
        lot_size=contract.lot_size,
        quantity=quantity,
        premium_total=float(limit * quantity),
        loss_at_stop=float((limit - stop) * quantity),
        delta=pick.delta,
        iv=pick.iv,
        spread_pct=pick.spread_pct,
        reasons=(proposal.reason, *pick.reasons),
    )


def block_reason(draft: Draft, state: RiskState, settings: SignalSettings) -> Optional[str]:
    """Why ``draft`` must not be published, the first that applies, or ``None``. A limit that is not set never
    blocks.

    The daily loss stop blocks once the day's loss has reached it, and when losing the draft's full premium on top
    would take the loss beyond it; reaching it exactly that way is allowed.
    """
    if state.kill_on:
        return "kill_switch"
    if state.open_signal:
        return "signal_open"
    if state.owner_position_open:
        return "owner_position_open"
    if state.published_today >= settings.max_signals_per_day:
        return "daily_signal_limit"
    if not state.alerts_ok:
        return "alerts_unavailable"
    if settings.max_premium is not None and draft.premium_total > settings.max_premium:
        return "premium_over_limit"
    if settings.daily_loss_stop is not None:
        stop, lost = _to_paise(settings.daily_loss_stop), _to_paise(state.loss_today)
        if lost >= stop or lost + _to_paise(draft.premium_total) > stop:
            return "daily_loss_stop"
    return None


def _reached(proposal: Proposal, index: float) -> bool:
    """Whether the index is already at or past the level that proves the proposal wrong."""
    if proposal.direction == "UP":
        return index <= proposal.invalidation
    return index >= proposal.invalidation


def _rules(settings: SignalSettings) -> PickRules:
    """Every rule is given: the picker's own defaults (such as 2 days to expiry) are not the wing's."""
    return PickRules(
        min_days_to_expiry=settings.min_days_to_expiry,
        allow_expiry_day=False,
        delta_low=settings.delta_low,
        delta_high=settings.delta_high,
        target_delta=settings.target_delta,
        max_spread_pct=settings.max_spread_pct,
        min_open_interest=settings.min_open_interest,
        min_volume=settings.min_volume,
    )


def _chain_row(contract: Contract, quote: Quote) -> ChainRow:
    return ChainRow(
        OptionContract(
            _UNDERLYING, contract.kind, contract.strike, contract.expiry, contract.lot_size, contract.symbol, _EXCHANGE
        ),
        OptionQuote(quote.bid, quote.ask, quote.last_price, quote.open_interest, quote.volume),
    )


def _exact(value: float) -> Decimal:
    """The number as written (140.55), not the binary fraction nearest to it."""
    return Decimal(str(value))


def _to_paise(rupees: float) -> Decimal:
    """An amount to the nearest paisa, so that the error of a float sum cannot decide a limit."""
    return _exact(rupees).quantize(_PAISA, rounding=ROUND_HALF_UP)


def _to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (price / tick).to_integral_value(rounding=rounding) * tick
