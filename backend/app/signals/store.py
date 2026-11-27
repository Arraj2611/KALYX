"""The signal wing's own record: every decision, every signal, what the owner reported and which alerts went out.

One SQLite file. Times go in as UTC and are read back as aware UTC; a "day" is a day in India. What a signal said
when it was made cannot be changed afterwards, only what happened to it.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Integer, String, create_engine, func, select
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


class SignalStore:
    def __init__(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{path.as_posix()}", connect_args={"timeout": 30})
        _Base.metadata.create_all(engine)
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

    def open_signals(self) -> list[Signal]:
        """Pending or filled, of every kind and day, oldest first."""
        return self._signals(_SignalRow.state.in_(_OPEN_STATES))

    def signals_on(self, day: date, kind: Optional[SignalKind] = None) -> list[Signal]:
        """Those made on that India day, oldest first."""
        wanted = [_SignalRow.day == day]
        if kind is not None:
            wanted.append(_SignalRow.kind == kind)
        return self._signals(*wanted)

    def update_signal(self, signal_id: str, /, **changed) -> None:
        """Record what happened to a signal. Raises ``KeyError`` for an unknown id and ``ValueError`` for anything
        but its state, fill price, exit price and exit reason."""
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

    def proposed_sides(self, day: date) -> set[str]:
        """The directions already published or blocked that day. Baselines are not proposals of the rule."""
        statement = select(_SignalRow.direction).where(
            _SignalRow.day == day, _SignalRow.kind.in_(("published", "blocked"))
        )
        with self._sessions() as session:
            return set(session.scalars(statement))

    def published_today(self, day: date) -> int:
        statement = select(func.count()).select_from(_SignalRow).where(
            _SignalRow.day == day, _SignalRow.kind == "published"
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

    def owner_position_open(self) -> bool:
        """Whether the owner reported taking something, on any day, and has not reported closing it."""
        taken = select(_ReportRow.signal_id).where(_ReportRow.action == "took")
        closed = select(_ReportRow.signal_id).where(_ReportRow.action == "closed")
        with self._sessions() as session:
            return session.scalars(taken.where(_ReportRow.signal_id.not_in(closed)).limit(1)).first() is not None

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
