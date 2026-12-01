import hashlib
from datetime import datetime, timezone

import pytest

from laya_shadow.models import StoryText, make_session_factory
from laya_shadow.poller import poll_feeds
from laya_shadow.reader import ReadResult
from laya_shadow.recorder import ShadowRecorder
from tests.test_feeds import FakeBaseline, FakeReader, FakeScorer, feed, matcher

TEXT = "Reliance reports record quarterly profit, up 18% on retail and Jio."


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def make():
    factory = make_session_factory("sqlite://")
    return ShadowRecorder(factory), factory


def test_save_then_load_round_trips_text():
    recorder, _ = make()
    h = recorder.save_text(TEXT, "https://x/a", "Feed", "article", utc(2026, 11, 5))
    assert recorder.load_text(h) == TEXT
    assert h == hashlib.sha256(TEXT.encode()).hexdigest()


def test_saving_the_same_text_twice_keeps_one_row():
    recorder, factory = make()
    first = recorder.save_text(TEXT, "https://x/a", "Feed", "article", utc(2026, 11, 5))
    second = recorder.save_text(TEXT, "https://x/a", "Feed", "article", utc(2026, 11, 5))
    assert first == second
    with factory() as session:
        assert session.query(StoryText).count() == 1


def test_new_rows_default_to_unreviewed_and_set_terms_status_updates_by_source():
    recorder, factory = make()
    recorder.save_text(TEXT, "https://x/a", "Feed", "article", utc(2026, 11, 5))
    recorder.save_text("Other source text", "https://y/b", "Other", "article", utc(2026, 11, 5))
    with factory() as session:
        assert {row.terms_status for row in session.query(StoryText)} == {"unreviewed"}
    assert recorder.set_terms_status("Feed", "restricted") == 1
    with factory() as session:
        statuses = {row.source: row.terms_status for row in session.query(StoryText)}
    assert statuses == {"Feed": "restricted", "Other": "unreviewed"}
    with pytest.raises(ValueError):
        recorder.set_terms_status("Feed", "public")


def test_stored_row_records_provenance():
    recorder, factory = make()
    h = recorder.save_text(TEXT, "https://x/a", "Feed", "filing", utc(2026, 11, 5))
    with factory() as session:
        row = session.get(StoryText, h)
        assert (row.url, row.source, row.doc_kind, row.chars) == ("https://x/a", "Feed", "filing", len(TEXT))
        assert row.fetched_at is not None and row.published_at is not None


def test_empty_and_whitespace_text_is_not_stored():
    recorder, factory = make()
    assert recorder.save_text("", "https://x/a", "Feed", "article", utc(2026, 11, 5)) is None
    assert recorder.save_text("  \n\t ", "https://x/a", "Feed", "article", utc(2026, 11, 5)) is None
    with factory() as session:
        assert session.query(StoryText).count() == 0


def test_large_text_is_compressed_and_survives():
    recorder, factory = make()
    big = (TEXT + " ") * (5_000_000 // (len(TEXT) + 1))
    h = recorder.save_text(big, "https://x/a", "Feed", "article", utc(2026, 11, 5))
    assert recorder.load_text(h) == big
    with factory() as session:
        row = session.get(StoryText, h)
        assert len(row.text_z) < 0.05 * row.chars


def test_text_with_unpaired_surrogates_does_not_crash():
    recorder, _ = make()
    h = recorder.save_text("ok \ud800 end", "https://x/a", "Feed", "article", utc(2026, 11, 5))
    loaded = recorder.load_text(h)
    assert isinstance(loaded, str) and loaded.startswith("ok ") and loaded.endswith(" end")
    assert "\ud800" not in loaded


def test_load_text_of_unknown_hash_is_none():
    recorder, _ = make()
    assert recorder.load_text("0" * 64) is None


def poll(result):
    factory = make_session_factory("sqlite://")
    recorder = ShadowRecorder(factory)
    poll_feeds([feed("RIL and TCS lead gains")], matcher, FakeScorer(), FakeBaseline(), recorder, FakeReader(result))
    with factory() as session:
        return session.query(StoryText).all()


def test_poll_item_stores_text_once_for_a_multi_symbol_item():
    body = "RIL and TCS both rose sharply after the results."
    rows = poll(ReadResult("ok", body))
    assert len(rows) == 1
    assert rows[0].source == "economic_times" and rows[0].doc_kind == "article"
    assert rows[0].body_hash == hashlib.sha256(body.encode()).hexdigest()
    assert rows[0].url.startswith("https://economictimes")


@pytest.mark.parametrize("status", ["blocked", "no_text", "failed"])
def test_poll_item_stores_no_text_when_the_read_did_not_succeed(status):
    assert poll(ReadResult(status)) == []
