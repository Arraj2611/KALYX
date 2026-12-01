"""Record live prices into the event store, replay them from it, and import the collector's stories."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable

from sqlalchemy import create_engine, text

from harness.clock import Clock
from harness.store import EventStore

logger = logging.getLogger(__name__)

PriceSource = Callable[[list[str]], Awaitable[dict[str, float]]]

PRICE_TICK = "price_tick"
STORY = "story"


class RecordingPriceSource:
    """Wraps a live price source and stores every price it returns, stamped with the injected clock."""

    def __init__(self, inner: PriceSource, store: EventStore, clock: Clock) -> None:
        self._inner = inner
        self._store = store
        self._clock = clock

    async def __call__(self, symbols: list[str]) -> dict[str, float]:
        prices = await self._inner(symbols)
        moment = self._clock()
        for symbol, price in prices.items():
            if price and price > 0:
                self._store.add(
                    PRICE_TICK,
                    f"{symbol}|{moment.isoformat()}",
                    event_time=moment,
                    available_time=moment,
                    payload={"symbol": symbol, "price": float(price)},
                    source="recording",
                )
        return prices


def price_source_from_store(store: EventStore, clock: Clock) -> PriceSource:
    """A price source for replay: the latest recorded tick available as of the clock, 0.0 when none."""

    async def source(symbols: list[str]) -> dict[str, float]:
        now = clock()
        result: dict[str, float] = {}
        for symbol in symbols:
            tick = store.latest(PRICE_TICK, now, key_prefix=f"{symbol}|")
            result[symbol] = float(tick.payload["price"]) if tick is not None else 0.0
        return result

    return source


def _parse_time(value: object) -> datetime:
    """Raw SQL on SQLite returns time columns as text, naive and in UTC."""
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace(" ", "T"))
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


_SELECT = text(
    "SELECT symbol, headline_hash, published_at, observed_at, headline, source, url, doc_kind, body_hash "
    "FROM shadow_inference ORDER BY id"
)


def import_shadow_db(shadow_db_url: str, store: EventStore) -> dict[str, int]:
    """Copy the collector's stories into the store. Repeatable: rows already imported count as duplicates.

    ``observed_at`` (when the collector first saw the story) becomes ``available_time``; ``published_at`` is only
    the event time. Rows without an ``observed_at`` have no honest availability time and are skipped.
    Reads with plain SQL and never writes to the source.
    """
    kwargs = {"connect_args": {"timeout": 30}} if shadow_db_url.startswith("sqlite") else {}
    engine = create_engine(shadow_db_url, **kwargs)
    added = duplicates = 0
    try:
        with engine.connect() as connection:
            rows = connection.execute(_SELECT).mappings().all()
    finally:
        engine.dispose()
    for row in rows:
        if row["observed_at"] is None:
            logger.warning("skipping %s|%s: no observed_at", row["symbol"], row["headline_hash"])
            continue
        stored = store.add(
            STORY,
            f"{row['symbol']}|{row['headline_hash']}",
            event_time=_parse_time(row["published_at"]),
            available_time=_parse_time(row["observed_at"]),
            payload={
                "headline": row["headline"],
                "source": row["source"],
                "url": row["url"],
                "doc_kind": row["doc_kind"],
                "body_hash": row["body_hash"],
                "symbol": row["symbol"],
            },
            source=row["source"] or "",
        )
        if stored:
            added += 1
        else:
            duplicates += 1
    return {"added": added, "duplicates": duplicates}
