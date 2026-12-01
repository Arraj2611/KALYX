import asyncio
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from harness.clock import ControlledClock
from harness.recording import RecordingPriceSource, import_shadow_db, price_source_from_store
from harness.store import EventStore, make_session_factory

UTC = timezone.utc
START = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


def test_recording_price_source_records_one_tick_per_priced_symbol_and_skips_zero():
    store = EventStore(make_session_factory())
    clock = ControlledClock(START)

    async def inner(symbols):
        return {"TCS": 3500.5, "INFY": 0.0, "RELIANCE": 2900.0}

    source = RecordingPriceSource(inner, store, clock)
    result = run(source(["TCS", "INFY", "RELIANCE"]))
    assert result == {"TCS": 3500.5, "INFY": 0.0, "RELIANCE": 2900.0}
    assert store.count("price_tick") == 2
    items = store.as_of(START, kinds=["price_tick"])
    assert {i.key for i in items} == {f"TCS|{START.isoformat()}", f"RELIANCE|{START.isoformat()}"}
    assert all(i.event_time == START and i.available_time == START for i in items)
    assert {i.payload["symbol"]: i.payload["price"] for i in items} == {"TCS": 3500.5, "RELIANCE": 2900.0}


def test_price_source_from_store_returns_the_latest_tick_as_of_the_clock_and_zero_before_any():
    store = EventStore(make_session_factory())
    writer_clock = ControlledClock(START)

    async def inner(symbols):
        return {s: 100.0 + writer_clock().minute for s in symbols}

    recorder = RecordingPriceSource(inner, store, writer_clock)
    run(recorder(["TCS"]))  # 09:00 -> 100
    writer_clock.advance(timedelta(minutes=5))
    run(recorder(["TCS"]))  # 09:05 -> 105
    writer_clock.advance(timedelta(minutes=5))
    run(recorder(["TCS"]))  # 09:10 -> 110

    replay_clock = ControlledClock(START - timedelta(minutes=1))
    source = price_source_from_store(store, replay_clock)
    assert run(source(["TCS", "INFY"])) == {"TCS": 0.0, "INFY": 0.0}
    replay_clock.set(START + timedelta(minutes=7))
    assert run(source(["TCS", "INFY"])) == {"TCS": 105.0, "INFY": 0.0}
    replay_clock.set(START + timedelta(minutes=10))
    assert run(source(["TCS"])) == {"TCS": 110.0}


def _make_shadow(path):
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute(
        "CREATE TABLE shadow_inference (id INTEGER PRIMARY KEY, observed_at DATETIME, published_at DATETIME NOT NULL, "
        "symbol VARCHAR NOT NULL, headline TEXT NOT NULL, headline_hash VARCHAR(64) NOT NULL, source VARCHAR, "
        "url TEXT, doc_kind VARCHAR, body_hash VARCHAR(64), answers JSON)"
    )
    rows = [
        ("2026-11-05 12:00:00.000000", "2026-11-05 09:00:00.000000", "RELIANCE", "Reliance posts profit", "h1", "rss", "http://x/1", "article", "b1"),
        ("2026-11-05 12:05:00.000000", "2026-11-05 09:30:00.000000", "TCS", "TCS wins deal", "h2", "nse", "http://x/2", "filing", None),
    ]
    connection.executemany(
        "INSERT INTO shadow_inference (observed_at, published_at, symbol, headline, headline_hash, source, url, doc_kind, body_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    connection.commit()
    return connection


def test_import_shadow_db_maps_observed_at_to_available_time_and_is_repeatable(tmp_path):
    path = tmp_path / "shadow.db"
    _make_shadow(path).close()
    store = EventStore(make_session_factory())
    url = f"sqlite:///{path}"

    assert import_shadow_db(url, store) == {"added": 2, "duplicates": 0}
    assert import_shadow_db(url, store) == {"added": 0, "duplicates": 2}

    assert store.as_of(datetime(2026, 11, 5, 11, 0, tzinfo=UTC)) == []  # published earlier, not yet observed
    [item] = store.as_of(datetime(2026, 11, 5, 12, 0, tzinfo=UTC))
    assert item.kind == "story" and item.key == "RELIANCE|h1"
    assert item.event_time == datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    assert item.available_time == datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    assert item.payload == {
        "headline": "Reliance posts profit",
        "source": "rss",
        "url": "http://x/1",
        "doc_kind": "article",
        "body_hash": "b1",
        "symbol": "RELIANCE",
    }
    assert store.count("story") == 2


def test_import_shadow_db_survives_a_concurrent_writer(tmp_path):
    # In rollback-journal mode an EXCLUSIVE lock blocks readers, so the import must wait on the busy
    # timeout. With no timeout it fails at once with "database is locked".
    path = tmp_path / "shadow.db"
    writer = _make_shadow(path)
    writer.isolation_level = None
    writer.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(1.0, lambda: writer.execute("COMMIT"))
    release.start()
    store = EventStore(make_session_factory())
    started = time.monotonic()
    try:
        result = import_shadow_db(f"sqlite:///{path}", store)
        waited = time.monotonic() - started
    finally:
        release.join()
        writer.close()
    assert result == {"added": 2, "duplicates": 0}
    assert waited >= 0.9  # it really did have to wait for the writer
    assert waited < 25
