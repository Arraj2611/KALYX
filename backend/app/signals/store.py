"""The signal wing's own record: every decision, every signal, what the owner reported and which alerts went out.

One SQLite file. Times go in as UTC and are read back as aware UTC; a "day" is a day in India. What a signal said
when it was made cannot be changed afterwards, only what happened to it.

The owner's commands write reports from another process while the wing has the file open, so it is kept in WAL mode
and every connection waits for a lock instead of failing. A file made before a column existed gets the column.

Dry-run and hand-trading records share the file. Where a ``dry_run`` argument is given, only that mode's records are
looked at; without it, both.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, Float, Integer, String, create_engine, event, func, inspect, select, text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.signals.builder import Draft

_IST = ZoneInfo("Asia/Kolkata")

SignalKind = Literal["published", "blocked", "baseline"]
State = Literal["pending", "filled", "exited", "expired", "unscored"]

_STATES = ("pending", "filled", "exited", "expired", "unscored")
_OPEN_STATES = ("pending", "filled")
_MAY_CHANGE = frozenset({"state", "fill_price", "exit_price", "exit_reason"})


@dataclass(frozen=True)
class Signal(Draft):
    """A priced draft as it was recorded, and what has happened to it. The fill and exit prices are the system's
    own; what the owner did is in the reports."""

    signal_id: str  # "YYYYMMDD-HHMM-NN": India date and time, and a number that runs through the day
    kind: SignalKind
    state: State
    dry_run: bool
    settings_version: str
    created_at: datetime  # aware UTC
    fill_price: Optional[float] = None
    exit_price: Optional[float] = None
    exit_reason: Optional[str] = None
    evidence: str = "UNPROVEN"
    paired_with: Optional[str] = None  # on a baseline: the id of the rule's signal made in the same cycle


@dataclass(frozen=True)
class DecisionRecord:
    at: datetime
    status: str  # published, blocked or no_trade
    reason: str
    signal_id: Optional[str]
    settings_version: str
    snapshot_key: Optional[str]  # None when no snapshot was saved


@dataclass(frozen=True)
class Report:
    """What the owner says they did: took, skipped or closed."""

    signal_id: str
    action: str
    price: Optional[float]
    at: datetime


@dataclass(frozen=True)
class Outgoing:
    """An alert to be sent. With ``once``, a second alert of the same signal, track and kind is not queued.
    ``stale_after``: past this time it is no longer sent. ``signal_id`` is empty for an alert about no one signal."""

    signal_id: str
    track: str  # "system", "owner", or "all" for an alert about no one signal
    kind: str
    text: str
    at: datetime
    dry_run: bool  # the mode that queued it, and the only one that sends it
    stale_after: Optional[datetime] = None
    once: bool = True


@dataclass(frozen=True)
class MarketSeen:
    """The market a system fill or exit was judged on, kept so that it can be checked and replayed. ``event`` is
    ``fill``, ``exit`` or ``unscored``. ``index`` is the index value used: ``None`` when missing or frozen. The quote's
    fields are ``None`` when there was no quote."""

    event: str
    at: datetime
    received_at: Optional[datetime]
    last_trade_time: Optional[datetime]
    bid: Optional[float]
    ask: Optional[float]
    index: Optional[float]


@dataclass(frozen=True)
class Alert:
    """An alert as stored, with what became of it."""

    id: int
    signal_id: str
    track: str
    kind: str
    text: Optional[str]
    at: datetime
    delivered: bool
    attempts: int
    stale_after: Optional[datetime]
    dropped: bool


class _UtcTime(TypeDecorator):
    """SQLite keeps no time zone: aware times only go in, as UTC, and come out as aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        return None if value is None else _utc(value).replace(tzinfo=None)

    def process_result_value(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        return None if value is None else value.replace(tzinfo=timezone.utc)


class _Base(DeclarativeBase):
    """This store's own metadata."""


class _SignalRow(_Base):
    """The columns carry the names of ``Signal``'s fields, plus the India day it was made on."""

    __tablename__ = "signal"

    signal_id: Mapped[str] = mapped_column(String, primary_key=True)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, index=True)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False)
    settings_version: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    fill_price: Mapped[Optional[float]] = mapped_column(Float)
    exit_price: Mapped[Optional[float]] = mapped_column(Float)
    exit_reason: Mapped[Optional[str]] = mapped_column(String)
    evidence: Mapped[str] = mapped_column(String, nullable=False)
    direction: Mapped[str] = mapped_column(String, nullable=False)
    symbol: Mapped[str] = mapped_column(String, nullable=False)
    expiry: Mapped[date] = mapped_column(Date, nullable=False)
    strike: Mapped[float] = mapped_column(Float, nullable=False)
    side: Mapped[str] = mapped_column(String, nullable=False)
    limit: Mapped[float] = mapped_column("limit_price", Float, nullable=False)
    stop: Mapped[float] = mapped_column(Float, nullable=False)
    target: Mapped[float] = mapped_column(Float, nullable=False)
    invalidation: Mapped[float] = mapped_column(Float, nullable=False)
    valid_until: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    time_stop: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    premium_total: Mapped[float] = mapped_column(Float, nullable=False)
    loss_at_stop: Mapped[float] = mapped_column(Float, nullable=False)
    delta: Mapped[float] = mapped_column(Float, nullable=False)
    iv: Mapped[float] = mapped_column(Float, nullable=False)
    spread_pct: Mapped[float] = mapped_column(Float, nullable=False)
    reasons: Mapped[list] = mapped_column(JSON, nullable=False)
    paired_with: Mapped[Optional[str]] = mapped_column(String)


class _DecisionRow(_Base):
    __tablename__ = "decision"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    at: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    signal_id: Mapped[Optional[str]] = mapped_column(String)
    settings_version: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_key: Mapped[Optional[str]] = mapped_column(String)


class _ReportRow(_Base):
    __tablename__ = "report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    price: Mapped[Optional[float]] = mapped_column(Float)
    at: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)


class _AlertRow(_Base):
    __tablename__ = "alert"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    track: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    at: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    delivered: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Added for the outbox; a file made before them gets them, empty.
    text: Mapped[Optional[str]] = mapped_column(String)
    attempts: Mapped[Optional[int]] = mapped_column(Integer)
    last_try_at: Mapped[Optional[datetime]] = mapped_column(_UtcTime)
    stale_after: Mapped[Optional[datetime]] = mapped_column(_UtcTime)
    dropped: Mapped[Optional[bool]] = mapped_column(Boolean)
    # Empty on alerts queued before it was kept; there was only the dry run then.
    dry_run: Mapped[Optional[bool]] = mapped_column(Boolean)


class _SeenRow(_Base):
    """One per system fill or exit; a file made before it gets the table, empty."""

    __tablename__ = "market_seen"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    event: Mapped[str] = mapped_column(String, nullable=False)
    at: Mapped[datetime] = mapped_column(_UtcTime, nullable=False)
    received_at: Mapped[Optional[datetime]] = mapped_column(_UtcTime)
    last_trade_time: Mapped[Optional[datetime]] = mapped_column(_UtcTime)
    bid: Mapped[Optional[float]] = mapped_column(Float)
    ask: Mapped[Optional[float]] = mapped_column(Float)
    index: Mapped[Optional[float]] = mapped_column("index_value", Float)


_LOCK_WAIT_SECONDS = 30


class SignalStore:
    """Safe to use from more than one thread: each call has its own session."""

    def __init__(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{path.as_posix()}", connect_args={"timeout": _LOCK_WAIT_SECONDS})
        event.listen(engine, "connect", _on_connect)
        _Base.metadata.create_all(engine)
        _add_missing_columns(engine)
        self._sessions = sessionmaker(bind=engine, expire_on_commit=False)

    # --- decisions ------------------------------------------------------------------------------------------------

    def add_decision(
        self,
        at: datetime,
        status: str,
        reason: str,
        signal_id: Optional[str],
        settings_version: str,
        snapshot_key: Optional[str],
        signals: Sequence[Signal] = (),
    ) -> None:
        """One cycle's decision and the signals it made, all written or none."""
        with self._sessions.begin() as session:
            session.add(_DecisionRow(
                day=_india_day(at), at=at, status=status, reason=reason, signal_id=signal_id,
                settings_version=settings_version, snapshot_key=snapshot_key,
            ))
            session.add_all([_signal_row(signal) for signal in signals])

    def decisions(self, day: date) -> list[DecisionRecord]:
        """In the order they were recorded."""
        statement = select(_DecisionRow).where(_DecisionRow.day == day).order_by(_DecisionRow.id)
        with self._sessions() as session:
            return [_copy(DecisionRecord, row) for row in session.scalars(statement)]

    # --- signals --------------------------------------------------------------------------------------------------

    def new_signal_ids(self, at: datetime, count: int) -> list[str]:
        """The next ``count`` ids for signals made at ``at``. Their numbers go on from the highest of that India
        day already stored, so no restart repeats one."""
        local = _utc(at).astimezone(_IST)
        statement = select(_SignalRow.signal_id).where(_SignalRow.signal_id.startswith(f"{local:%Y%m%d}-"))
        with self._sessions() as session:
            highest = max((int(used.rsplit("-", 1)[1]) for used in session.scalars(statement)), default=0)
        return [f"{local:%Y%m%d-%H%M}-{highest + step:02d}" for step in range(1, count + 1)]

    def add_signal(self, signal: Signal) -> None:
        with self._sessions.begin() as session:
            session.add(_signal_row(signal))

    def signal(self, signal_id: str) -> Optional[Signal]:
        with self._sessions() as session:
            row = session.get(_SignalRow, signal_id)
            return None if row is None else _signal(row)

    def open_signals(self, dry_run: Optional[bool] = None) -> list[Signal]:
        """Pending or filled, of every kind and day, oldest first."""
        return self._signals(_SignalRow.state.in_(_OPEN_STATES), *_of_mode(dry_run))

    def signals_on(
        self, day: date, kind: Optional[SignalKind] = None, dry_run: Optional[bool] = None
    ) -> list[Signal]:
        """Those made on that India day, oldest first."""
        wanted = [_SignalRow.day == day, *_of_mode(dry_run)]
        if kind is not None:
            wanted.append(_SignalRow.kind == kind)
        return self._signals(*wanted)

    def every_signal(self) -> list[Signal]:
        """Every signal of every kind, mode and day, oldest first."""
        return self._signals()

    def update_signal(
        self, signal_id: str, /, alerts: Sequence[Outgoing] = (), seen: Optional[MarketSeen] = None, **changed
    ) -> None:
        """Record what happened to a signal, and queue the alerts that tell of it in the same transaction, so that
        neither is kept without the other; ``seen``, the market it was judged on, goes in the same transaction.
        Raises ``KeyError`` for an unknown id and ``ValueError`` for anything but its state, fill price, exit price
        and exit reason."""
        refused = sorted(changed.keys() - _MAY_CHANGE)
        if refused:
            raise ValueError(f"cannot be changed on a signal: {', '.join(refused)}")
        if "state" in changed and changed["state"] not in _STATES:
            raise ValueError(f"unknown state: {changed['state']!r}")
        with self._sessions.begin() as session:
            row = session.get(_SignalRow, signal_id)
            if row is None:
                raise KeyError(f"no signal {signal_id}")
            for name, value in changed.items():
                setattr(row, name, value)
            if seen is not None:
                session.add(_SeenRow(signal_id=signal_id, **{f.name: getattr(seen, f.name) for f in fields(MarketSeen)}))
            _queue(session, alerts)

    def market_seen(self, signal_id: str) -> list[MarketSeen]:
        """The market each system fill and exit of a signal was judged on, in the order they happened."""
        statement = select(_SeenRow).where(_SeenRow.signal_id == signal_id).order_by(_SeenRow.id)
        with self._sessions() as session:
            return [_copy(MarketSeen, row) for row in session.scalars(statement)]

    def proposed_sides(self, day: date, dry_run: Optional[bool] = None) -> set[str]:
        """The directions already published or blocked that day. Baselines are not proposals of the rule."""
        statement = select(_SignalRow.direction).where(
            _SignalRow.day == day, _SignalRow.kind.in_(("published", "blocked")), *_of_mode(dry_run)
        )
        with self._sessions() as session:
            return set(session.scalars(statement))

    def published_today(self, day: date, dry_run: Optional[bool] = None) -> int:
        statement = select(func.count()).select_from(_SignalRow).where(
            _SignalRow.day == day, _SignalRow.kind == "published", *_of_mode(dry_run)
        )
        with self._sessions() as session:
            return int(session.scalar(statement))

    def _signals(self, *wanted) -> list[Signal]:
        statement = select(_SignalRow).where(*wanted).order_by(_SignalRow.created_at, _SignalRow.signal_id)
        with self._sessions() as session:
            return [_signal(row) for row in session.scalars(statement)]

    # --- what the owner did ---------------------------------------------------------------------------------------

    def add_report(self, signal_id: str, action: str, price: Optional[float], at: datetime) -> None:
        with self._sessions.begin() as session:
            session.add(_ReportRow(signal_id=signal_id, action=action, price=price, at=at))

    def reports(self, signal_id: str) -> list[Report]:
        """In the order they were made."""
        statement = select(_ReportRow).where(_ReportRow.signal_id == signal_id).order_by(_ReportRow.id)
        with self._sessions() as session:
            return [_copy(Report, row) for row in session.scalars(statement)]

    def open_positions(self, dry_run: Optional[bool] = None) -> list[Report]:
        """The owner's "took" reports, of any day, with no report of closing, oldest first. One whose signal is not
        stored belongs to every mode."""
        closed = select(_ReportRow.signal_id).where(_ReportRow.action == "closed")
        statement = select(_ReportRow).where(_ReportRow.action == "took", _ReportRow.signal_id.not_in(closed))
        if dry_run is not None:
            others = select(_SignalRow.signal_id).where(_SignalRow.dry_run.is_(not dry_run))
            statement = statement.where(_ReportRow.signal_id.not_in(others))
        with self._sessions() as session:
            return [_copy(Report, row) for row in session.scalars(statement.order_by(_ReportRow.id))]

    def owner_position_open(self, dry_run: Optional[bool] = None) -> bool:
        """Whether the owner reported taking something, on any day, and has not reported closing it."""
        return bool(self.open_positions(dry_run))

    # --- alerts ---------------------------------------------------------------------------------------------------

    def add_alert(self, signal_id: str, track: str, kind: str, at: datetime, delivered: bool) -> None:
        with self._sessions.begin() as session:
            session.add(_AlertRow(signal_id=signal_id, track=track, kind=kind, at=at, delivered=delivered))

    def alert_sent(self, signal_id: str, track: str, kind: str) -> bool:
        """Whether an alert of this kind was delivered; a failed attempt does not count."""
        statement = select(_AlertRow.id).where(
            _AlertRow.signal_id == signal_id, _AlertRow.track == track, _AlertRow.kind == kind,
            _AlertRow.delivered.is_(True),
        ).limit(1)
        with self._sessions() as session:
            return session.scalars(statement).first() is not None

    def queue_alerts(self, alerts: Sequence[Outgoing]) -> list[int]:
        """Queue them in one transaction; the ids of those queued, leaving out each kept to ``once`` that was
        queued before."""
        with self._sessions.begin() as session:
            return _queue(session, alerts)

    def alert_kinds(self, signal_id: str, track: str) -> set[str]:
        """The kinds ever queued or sent for this signal and track."""
        statement = select(_AlertRow.kind).where(_AlertRow.signal_id == signal_id, _AlertRow.track == track)
        with self._sessions() as session:
            return set(session.scalars(statement))

    def undelivered_alerts(self, dry_run: Optional[bool] = None) -> list[Alert]:
        """Queued, neither delivered nor dropped, oldest first."""
        statement = select(_AlertRow).where(
            _AlertRow.delivered.is_(False), _AlertRow.text.is_not(None), _AlertRow.dropped.is_not(True),
        ).order_by(_AlertRow.id)
        if dry_run is not None:
            queued_by_dry_run = _AlertRow.dry_run.is_not(False)
            statement = statement.where(queued_by_dry_run if dry_run else _AlertRow.dry_run.is_(False))
        with self._sessions() as session:
            return [_alert(row) for row in session.scalars(statement)]

    def mark_delivery(self, alert_id: int, delivered: bool, at: datetime) -> None:
        """The result of one attempt to send it."""
        with self._sessions.begin() as session:
            row = session.get(_AlertRow, alert_id)
            row.attempts = (row.attempts or 0) + 1
            row.last_try_at = at
            row.delivered = bool(delivered)

    def drop_alert(self, alert_id: int, at: datetime) -> None:
        """It is no longer to be sent."""
        with self._sessions.begin() as session:
            row = session.get(_AlertRow, alert_id)
            row.dropped = True
            row.last_try_at = at


def _queue(session, alerts: Sequence[Outgoing]) -> list[int]:
    queued = []
    for alert in alerts:
        if alert.once:
            before = select(_AlertRow.id).where(
                _AlertRow.signal_id == alert.signal_id, _AlertRow.track == alert.track, _AlertRow.kind == alert.kind,
            ).limit(1)
            if session.scalars(before).first() is not None:
                continue
        row = _AlertRow(
            signal_id=alert.signal_id, track=alert.track, kind=alert.kind, at=alert.at, delivered=False,
            text=alert.text, attempts=0, stale_after=alert.stale_after, dropped=False, dry_run=alert.dry_run,
        )
        session.add(row)
        session.flush()
        queued.append(row.id)
    return queued


def _of_mode(dry_run: Optional[bool]) -> tuple:
    """The conditions that keep a query of signals to one mode."""
    return () if dry_run is None else (_SignalRow.dry_run.is_(dry_run),)


def _alert(row: _AlertRow) -> Alert:
    return Alert(
        id=row.id, signal_id=row.signal_id, track=row.track, kind=row.kind, text=row.text, at=row.at,
        delivered=bool(row.delivered), attempts=row.attempts or 0, stale_after=row.stale_after,
        dropped=bool(row.dropped),
    )


def _on_connect(connection, record) -> None:
    """WAL lets the owner's commands write while this process reads; a lock is waited for, not failed on."""
    cursor = connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {_LOCK_WAIT_SECONDS * 1000}")
        cursor.execute("PRAGMA journal_mode = WAL")
    finally:
        cursor.close()


def _add_missing_columns(engine: Engine) -> None:
    """Columns added to the tables since a file was made. Every added column may be empty."""
    found = inspect(engine)
    with engine.begin() as connection:
        for table in _Base.metadata.sorted_tables:
            have = {column["name"] for column in found.get_columns(table.name)}
            for column in table.columns:
                if column.name not in have:
                    kind = column.type.compile(dialect=engine.dialect)
                    connection.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {kind}'))


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("stored times must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _india_day(moment: datetime) -> date:
    return _utc(moment).astimezone(_IST).date()


def _signal_row(signal: Signal) -> _SignalRow:
    values = {field.name: getattr(signal, field.name) for field in fields(Signal)}
    values["reasons"] = list(signal.reasons)
    return _SignalRow(day=_india_day(signal.created_at), **values)


def _signal(row: _SignalRow) -> Signal:
    values = {field.name: getattr(row, field.name) for field in fields(Signal)}
    values["reasons"] = tuple(row.reasons)
    return Signal(**values)


def _copy(kind: type, row: _Base):
    """The dataclass ``kind`` filled from the row's attributes of the same names."""
    return kind(**{field.name: getattr(row, field.name) for field in fields(kind)})
