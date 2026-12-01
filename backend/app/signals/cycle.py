"""One cycle, one recorded decision: look at the market, propose, price, check the risk, write it down.

Nothing here places an order. The decision is taken as of the snapshot's own time, so a stored day replays to the
same decisions. A signal exists only once it is stored: what cannot be written is not published.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Callable, Literal, Optional
from zoneinfo import ZoneInfo

from app.markets.calendar import MarketCalendar
from app.signals.builder import Draft, RiskState, block_reason, build
from app.signals.models import Clock, DataError, MarketData
from app.signals.proposer import baseline, candles_stale, propose
from app.signals.settings import SignalSettings
from app.signals.snapshot import data_problems, index_frozen, previous_snapshot, save_snapshot, take_snapshot
from app.signals.store import Signal, SignalKind, SignalStore
from harness.store import EventStore

_IST = ZoneInfo("Asia/Kolkata")
_PAISA = Decimal("0.01")

Status = Literal["published", "blocked", "no_trade"]


@dataclass(frozen=True)
class CycleDeps:
    data: MarketData
    events: EventStore
    store: SignalStore
    calendar: MarketCalendar
    clock: Clock
    settings: SignalSettings
    kill_flag: Path
    # Asked right before a signal is published, and only then; never in a dry run, which sends no alert.
    alerts_ok: Callable[[], bool]
    dry_run: bool  # only records of this mode block or limit a signal


@dataclass(frozen=True)
class Decision:
    """What a cycle decided. ``signal`` is the stored signal of a published or blocked decision. ``recorded`` is
    false when even the decision could not be stored."""

    status: Status
    reason: str
    signal: Optional[Signal]
    at: datetime  # aware UTC
    recorded: bool = True
    first_error: Optional[str] = None  # the snapshot's first error, if it had any; shown, not recorded


@dataclass
class _Seen:
    """How far a cycle got, for the record of one that fails."""

    at: Optional[datetime] = None
    snapshot_key: Optional[str] = None
    first_error: Optional[str] = None


@dataclass(frozen=True)
class _Outcome:
    status: Status
    reason: str
    drafts: tuple[tuple[SignalKind, Draft], ...] = ()  # the rule's signal first, then its baseline


def run_cycle(deps: CycleDeps) -> Decision:
    """Decide once and record exactly one decision, whatever raises on the way."""
    seen = _Seen()
    try:
        outcome = _decide(deps, seen)
    except Exception as error:
        outcome = _failed(error)
    at = seen.at or deps.clock()
    try:
        return replace(_record(deps, at, seen.snapshot_key, outcome), first_error=seen.first_error)
    except Exception as error:  # nothing of that cycle was written: say so in its place
        outcome = _failed(error)
    try:
        return replace(_record(deps, at, seen.snapshot_key, outcome), first_error=seen.first_error)
    except Exception as error:
        return Decision("no_trade", f"decision not stored: {type(error).__name__}", None, at, recorded=False,
                        first_error=seen.first_error)


def kill_is_on(path: Path) -> bool:
    """Off only when there is certainly no flag file. One that cannot be looked at counts as on."""
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return True


def loss_today(store: SignalStore, day: date, dry_run: Optional[bool] = None) -> float:
    """Rupees lost on the published signals made that day: a positive number, wins taken off, never below 0, to the
    paisa. One the owner reported skipping counts nothing. Otherwise a signal's prices are the owner's when both
    entry and exit were reported. Without those, one that ended unscored counts its full premium, since its exit is
    unknown; any other counts the system's prices, and with no pair of them it is not closed."""
    lost = Decimal(0)
    for signal in store.signals_on(day, "published", dry_run):
        reported = {report.action: report.price for report in store.reports(signal.signal_id)}  # the last of each
        if "skipped" in reported:
            continue
        entry, exit_ = reported.get("took"), reported.get("closed")
        if entry is None or exit_ is None:
            if signal.state == "unscored":
                lost += Decimal(str(signal.premium_total))
                continue
            entry, exit_ = signal.fill_price, signal.exit_price
        if entry is not None and exit_ is not None:
            lost += (Decimal(str(entry)) - Decimal(str(exit_))) * signal.quantity
    return float(max(lost, Decimal(0)).quantize(_PAISA, rounding=ROUND_HALF_UP))


def _decide(deps: CycleDeps, seen: _Seen) -> _Outcome:
    settings = deps.settings
    snap = take_snapshot(deps.data, deps.clock, settings)
    seen.first_error = snap.errors[0] if snap.errors else None
    key = save_snapshot(deps.events, snap)
    now = snap.taken_at
    seen.at, seen.snapshot_key = now, key

    # A code with a symbol after a colon has only removed that contract.
    problems = [code for code in data_problems(snap, now, settings, deps.calendar) if ":" not in code]
    if problems:
        return _no_trade(", ".join(problems))
    # The index sets the strikes, the delta, the level that proves a signal wrong and the baseline: a stuck one is
    # no index. Judged from the stored snapshots alone, so that a replay decides the same.
    if index_frozen(previous_snapshot(deps.events, snap), snap):
        return _no_trade("index_frozen")
    if candles_stale(snap.candles, now, settings):
        return _no_trade("stale_candles")

    day = now.astimezone(_IST).date()
    proposal = propose(snap.candles, now, deps.store.proposed_sides(day, deps.dry_run), settings)
    if isinstance(proposal, str):
        return _no_trade(proposal)
    draft = build(snap, proposal, now, settings)
    if isinstance(draft, str):
        return _no_trade(draft)

    blocked = _block_reason(deps, draft, day)
    status: Status = "blocked" if blocked else "published"
    reason = blocked or proposal.reason
    drafts: list[tuple[SignalKind, Draft]] = [(status, draft)]

    # The pair is made whether the rule's signal goes out or not, and never counts against the rule.
    paired = build(snap, baseline(proposal, snap.index_price, day, settings.baseline_seed), now, settings)
    if isinstance(paired, str):
        reason += f"; baseline not built: {paired}"
    else:
        drafts.append(("baseline", paired))
    return _Outcome(status, reason, tuple(drafts))


def _block_reason(deps: CycleDeps, draft: Draft, day: date) -> Optional[str]:
    """Why the draft must not be published, or ``None``.

    In hand trading the alert channel is asked last, once nothing else blocks, so the answer is as fresh as it can be.
    Asking can take half a minute, in which the owner may stop the wing or report a trade: all is looked at again.
    """
    blocked = block_reason(draft, _risk_state(deps, day, alerts_ok=True), deps.settings)
    if blocked or deps.dry_run:
        return blocked
    alerts_ok = deps.alerts_ok()
    return block_reason(draft, _risk_state(deps, day, alerts_ok), deps.settings)


def _risk_state(deps: CycleDeps, day: date, alerts_ok: bool) -> RiskState:
    """Only this mode's records are counted: a dry run never blocks or limits hand trading, nor the other way."""
    open_signals = deps.store.open_signals(deps.dry_run)
    return RiskState(
        kill_on=kill_is_on(deps.kill_flag),
        open_signal=any(signal.kind == "published" for signal in open_signals),
        owner_position_open=deps.store.owner_position_open(deps.dry_run),
        published_today=deps.store.published_today(day, deps.dry_run),
        alerts_ok=alerts_ok,
        loss_today=loss_today(deps.store, day, deps.dry_run),
    )


def _record(deps: CycleDeps, at: datetime, snapshot_key: Optional[str], outcome: _Outcome) -> Decision:
    ids = deps.store.new_signal_ids(at, len(outcome.drafts)) if outcome.drafts else []
    signals = [
        Signal(
            **{field.name: getattr(draft, field.name) for field in fields(Draft)},
            signal_id=signal_id, kind=kind, state="pending", dry_run=deps.dry_run,
            settings_version=deps.settings.version, created_at=at,
            paired_with=ids[0] if kind == "baseline" else None,  # the rule's signal is always first
        )
        for signal_id, (kind, draft) in zip(ids, outcome.drafts)
    ]
    own = signals[0] if signals else None
    deps.store.add_decision(
        at, outcome.status, outcome.reason, None if own is None else own.signal_id, deps.settings.version,
        snapshot_key, signals=signals,
    )
    return Decision(outcome.status, outcome.reason, own, at)


def _no_trade(reason: str) -> _Outcome:
    return _Outcome("no_trade", reason)


def _failed(error: Exception) -> _Outcome:
    """A DataError's text has the secrets removed; any other error's text could hold anything, so only its type."""
    text = f": {' '.join(str(error).split())}" if isinstance(error, DataError) else ""
    return _no_trade(f"cycle_failed: {type(error).__name__}{text}")
