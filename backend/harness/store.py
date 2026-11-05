"""Point-in-time event store.

Every item has two times. ``event_time`` is when the thing happened or was published. ``available_time`` is
when the system could first have known it. Replay filters on ``available_time`` only, so a story published at
09:00 but first seen at 12:00 does not exist for a 11:00 replay.

SQLite does not keep time zones. Times go in as UTC and come back naive; every read normalises them to
timezone-aware UTC, so comparisons against an aware clock never mix naive and aware values.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence

from sqlalchemy import JSON, DateTime, Integer, String, UniqueConstraint, create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    """The harness's own metadata. Nothing here is registered on the app's Base."""


class StoredItem(Base):
    __tablename__ = "harness_item"
    __table_args__ = (UniqueConstraint("kind", "key", name="uq_harness_item_kind_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    key: Mapped[str] = mapped_column(String, nullable=False)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    available_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False, default="")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)


def make_session_factory(url: Optional[str] = None, engine: Optional[Engine] = None) -> Callable[[], Session]:
    """Create the harness tables if missing and return a session factory.

    With neither argument, an in-memory SQLite database. ``engine`` wins over ``url``.
    """
    if engine is None:
        if url is None or url in ("sqlite://", "sqlite:///:memory:"):
            engine = create_engine(
                "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
            )
        elif url.startswith("sqlite"):
            engine = create_engine(url, connect_args={"timeout": 30})
        else:
            engine = create_engine(url)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _require_aware(moment: datetime, name: str) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _canonical_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StoredItemView:
    """A detached read of one item, with times as timezone-aware UTC."""

    id: int
    kind: str
    key: str
    event_time: datetime
    available_time: datetime
    source: str
    payload: dict
    payload_hash: str


def _view(row: StoredItem) -> StoredItemView:
    return StoredItemView(
        id=row.id,
        kind=row.kind,
        key=row.key,
        event_time=_as_utc(row.event_time),
        available_time=_as_utc(row.available_time),
        source=row.source,
        payload=row.payload,
        payload_hash=row.payload_hash,
    )


class EventStore:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def add(
        self,
        kind: str,
        key: str,
        event_time: datetime,
        available_time: datetime,
        payload: dict[str, Any],
        source: str = "",
    ) -> bool:
        """Store one item. Returns False when (kind, key) is already there."""
        event_utc = _require_aware(event_time, "event_time")
        available_utc = _require_aware(available_time, "available_time")
        with self._session_factory() as session:
            exists = session.execute(
                select(StoredItem.id).where(StoredItem.kind == kind, StoredItem.key == key)
            ).first()
            if exists is not None:
                return False
            session.add(
                StoredItem(
                    kind=kind,
                    key=key,
                    event_time=event_utc,
                    available_time=available_utc,
                    source=source,
                    payload=payload,
                    payload_hash=_canonical_hash(payload),
                )
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
            return True

    def as_of(
        self,
        clock_time: datetime,
        kinds: Sequence[str] | None = None,
        since: datetime | None = None,
    ) -> list[StoredItemView]:
        """Items that were available at ``clock_time``, oldest availability first.

        ``since`` (inclusive) lower-bounds ``available_time``.
        """
        cutoff = _require_aware(clock_time, "clock_time")
        statement = select(StoredItem).where(StoredItem.available_time <= cutoff)
        if kinds is not None:
            statement = statement.where(StoredItem.kind.in_(list(kinds)))
        if since is not None:
            statement = statement.where(StoredItem.available_time >= _require_aware(since, "since"))
        statement = statement.order_by(StoredItem.available_time, StoredItem.id)
        with self._session_factory() as session:
            return [_view(row) for row in session.execute(statement).scalars()]

    def latest(self, kind: str, clock_time: datetime, key_prefix: str = "") -> StoredItemView | None:
        """The most recently available item of ``kind`` as of ``clock_time`` whose key starts with ``key_prefix``."""
        cutoff = _require_aware(clock_time, "clock_time")
        statement = select(StoredItem).where(StoredItem.kind == kind, StoredItem.available_time <= cutoff)
        if key_prefix:
            statement = statement.where(StoredItem.key.startswith(key_prefix, autoescape=True))
        statement = statement.order_by(StoredItem.available_time.desc(), StoredItem.id.desc()).limit(1)
        with self._session_factory() as session:
            row = session.execute(statement).scalars().first()
            return _view(row) if row is not None else None

    def count(self, kind: str | None = None) -> int:
        statement = select(func.count()).select_from(StoredItem)
        if kind is not None:
            statement = statement.where(StoredItem.kind == kind)
        with self._session_factory() as session:
            return int(session.execute(statement).scalar_one())
