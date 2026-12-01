import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine

from harness.store import EventStore, make_session_factory

UTC = timezone.utc


def t(hour, minute=0):
    return datetime(2026, 11, 5, hour, minute, tzinfo=UTC)


@pytest.fixture
def store():
    return EventStore(make_session_factory())


def test_as_of_hides_items_not_yet_available_even_if_published_earlier(store):
    # Published at 09:00 but only observed at 12:00: a replay at 11:00 must not see it.
    assert store.add("story", "RELIANCE|h1", event_time=t(9), available_time=t(12), payload={"headline": "x"})
    assert store.as_of(t(11)) == []
    seen = store.as_of(t(12))
    assert [item.key for item in seen] == ["RELIANCE|h1"]


def test_calendar_items_may_be_available_before_their_event(store):
    assert store.add("calendar", "rbi-policy", event_time=t(14), available_time=t(8), payload={"name": "RBI policy"})
    items = store.as_of(t(9), kinds=["calendar"])
    assert len(items) == 1
    assert items[0].event_time > items[0].available_time


def test_as_of_filters_by_kind_and_since_and_orders_by_available_time(store):
    store.add("story", "b", t(9), t(11), {})
    store.add("story", "a", t(9), t(10), {})
    store.add("price_tick", "p", t(9), t(10, 30), {})
    assert [i.key for i in store.as_of(t(12))] == ["a", "p", "b"]
    assert [i.key for i in store.as_of(t(12), kinds=["story"])] == ["a", "b"]
    assert [i.key for i in store.as_of(t(12), since=t(10, 30))] == ["p", "b"]
    assert store.count() == 3
    assert store.count("story") == 2


def test_duplicates_are_ignored_and_naive_times_rejected(store):
    assert store.add("story", "k", t(9), t(10), {"v": 1}) is True
    assert store.add("story", "k", t(9), t(10), {"v": 2}) is False
    assert store.count() == 1
    assert store.as_of(t(10))[0].payload == {"v": 1}
    # Same key under another kind is a different item.
    assert store.add("price_tick", "k", t(9), t(10), {}) is True
    naive = datetime(2026, 11, 5, 9)
    with pytest.raises(ValueError):
        store.add("story", "n1", naive, t(10), {})
    with pytest.raises(ValueError):
        store.add("story", "n2", t(9), naive, {})
    with pytest.raises(ValueError):
        store.as_of(naive)
    assert store.count() == 2


def test_payload_hash_is_sha256_of_canonical_json(store):
    store.add("story", "k", t(9), t(10), {"b": 1, "a": [1, 2]})
    item = store.as_of(t(10))[0]
    assert item.payload_hash == hashlib.sha256(b'{"a":[1,2],"b":1}').hexdigest()


def test_times_read_back_from_sqlite_are_utc_aware(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'store.db'}")
    store = EventStore(make_session_factory(engine=engine))
    ist = timezone(timedelta(hours=5, minutes=30))
    store.add("story", "k", datetime(2026, 11, 5, 14, 30, tzinfo=ist), datetime(2026, 11, 5, 15, 0, tzinfo=ist), {})
    [item] = store.as_of(t(10))
    assert item.event_time.tzinfo is not None and item.event_time.utcoffset() == timedelta(0)
    assert item.available_time.utcoffset() == timedelta(0)
    assert item.event_time == t(9)
    assert item.available_time == t(9, 30)
    # The boundary is exact, so the guard is not comparing naive to aware or shifting by an offset.
    assert store.as_of(t(9, 29)) == []
    assert len(store.as_of(t(9, 30))) == 1


def test_latest_returns_newest_available_item_with_key_prefix(store):
    store.add("price_tick", "TCS|1", t(9), t(9), {"price": 1.0})
    store.add("price_tick", "TCS|2", t(10), t(10), {"price": 2.0})
    store.add("price_tick", "TCS|3", t(11), t(11), {"price": 3.0})
    store.add("price_tick", "TCSX|9", t(10, 30), t(10, 30), {"price": 9.0})
    assert store.latest("price_tick", t(10, 45), "TCS|").payload["price"] == 2.0
    assert store.latest("price_tick", t(8), "TCS|") is None
