"""Event-store registration: honest availability times (the point-in-time rule) for archived files."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from harness.sensors.nse_archive_store import SavedFile
from harness.sensors.nse_catalog import FileFormat, FileKind, assumed_available_time, event_time_for
from harness.sensors.nse_register import RegisteredFile, RegistrationError, availability_for, register_file
from harness.store import EventStore, make_session_factory

DAY = date(2024, 6, 4)
BOUND = datetime(2024, 6, 5, 2, 30, tzinfo=timezone.utc)  # 08:00 IST next day
URL = "https://nsearchives.example/cash/2024/JUN/cm04JUN2024bhav.csv.zip"
SHA = "ab" * 32


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _saved(sha: str = SHA, *, is_revision: bool = False) -> SavedFile:
    return SavedFile(path=Path("data/cash/2024-06-04.zip"), sha256=sha, bytes=1234, is_revision=is_revision)


@pytest.fixture()
def events() -> EventStore:
    return EventStore(make_session_factory("sqlite://"))


def _register(events, saved=None, *, fmt=FileFormat.OLD, kind=FileKind.CASH, day=DAY, fetched_at):
    return register_file(
        events, saved or _saved(), kind=kind, fmt=fmt, day=day, url=URL, fetched_at=fetched_at
    )


def test_old_file_fetched_years_later_is_assumed_at_the_bound():
    available, label = availability_for(DAY, _utc(2026, 11, 24, 9, 0))
    assert available == BOUND
    assert label == "assumed"


def test_file_fetched_the_same_evening_is_observed_at_the_fetch_time():
    fetched = _utc(2024, 6, 4, 14, 0)
    available, label = availability_for(DAY, fetched)
    assert available == fetched
    assert label == "observed"


def test_a_fetch_exactly_at_the_bound_is_observed():
    available, label = availability_for(DAY, BOUND)
    assert available == BOUND
    assert label == "observed"
    assert assumed_available_time(DAY) == BOUND


def test_naive_fetched_at_is_rejected():
    with pytest.raises(ValueError):
        availability_for(DAY, datetime(2024, 6, 4, 14, 0))


def test_registered_item_payload_and_key(events):
    fetched = _utc(2026, 11, 24, 9, 0)
    result = _register(events, fetched_at=fetched)

    assert isinstance(result, RegisteredFile)
    assert result.added is True
    assert result.key == f"cash|old|2024-06-04|{SHA[:16]}"
    assert len(SHA[:16]) == 16 and SHA[:16] in result.key
    assert result.available_time == BOUND
    assert result.availability == "assumed"

    items = events.as_of(_utc(2030, 1, 1), kinds=["nse_file"])
    assert len(items) == 1
    item = items[0]
    assert item.key == result.key
    assert item.event_time == event_time_for(DAY)
    assert item.available_time == BOUND
    assert item.source == "nse_archive"
    assert item.payload == {
        "kind": "cash",
        "format": "old",
        "trading_date": "2024-06-04",
        "url": URL,
        "sha256": SHA,
        "bytes": 1234,
        "path": str(Path("data/cash/2024-06-04.zip")),
        "fetched_at": fetched.isoformat(),
        "availability": "assumed",
        "terms_status": "unreviewed",
    }


def test_two_formats_for_one_day_get_distinct_keys(events):
    fetched = _utc(2024, 6, 4, 14, 0)
    old = _register(events, fmt=FileFormat.OLD, fetched_at=fetched)
    new = _register(events, fmt=FileFormat.NEW, fetched_at=fetched)
    assert old.key != new.key
    assert old.added and new.added
    assert events.count("nse_file") == 2


def test_a_revision_is_a_new_item_observed_at_the_fetch_time(events):
    first = _register(events, _saved("aa" * 32), fetched_at=_utc(2024, 6, 4, 14, 0))
    fetched = _utc(2026, 11, 24, 9, 0)  # far past the bound
    revised = _register(events, _saved("bb" * 32, is_revision=True), fetched_at=fetched)

    assert revised.added is True
    assert revised.key != first.key
    assert revised.availability == "observed"
    assert revised.available_time == fetched  # not clamped back to the bound
    assert events.count("nse_file") == 2


def test_registering_the_same_file_twice_adds_once(events):
    fetched = _utc(2024, 6, 4, 14, 0)
    first = _register(events, fetched_at=fetched)
    second = _register(events, fetched_at=_utc(2024, 6, 4, 15, 0))
    assert first.added is True
    assert second.added is False
    assert second.key == first.key
    assert events.count("nse_file") == 1


def test_a_replay_clock_before_the_bound_cannot_see_a_backfilled_file(events):
    _register(events, fetched_at=_utc(2026, 11, 24, 9, 0))
    assert events.as_of(_utc(2024, 6, 5, 2, 29), kinds=["nse_file"]) == []
    seen = events.as_of(_utc(2024, 6, 5, 2, 30), kinds=["nse_file"])
    assert len(seen) == 1


IST = ZoneInfo("Asia/Kolkata")


def test_a_fetch_before_the_close_is_rejected_and_nothing_is_stored(events):
    early = datetime(2024, 6, 4, 10, 0, tzinfo=IST)  # 10:00 IST, before the 15:30 IST close
    with pytest.raises(RegistrationError) as excinfo:
        _register(events, fetched_at=early)
    message = str(excinfo.value)
    assert "cash" in message and "old" in message and "2024-06-04" in message
    assert events.count("nse_file") == 0


def test_a_revision_fetched_before_the_close_is_rejected_and_nothing_is_stored(events):
    early = datetime(2024, 6, 4, 10, 0, tzinfo=IST)
    with pytest.raises(RegistrationError):
        _register(events, _saved(is_revision=True), fetched_at=early)
    assert events.count("nse_file") == 0


def test_a_fetch_exactly_at_the_close_is_accepted_as_observed(events):
    close = datetime(2024, 6, 4, 15, 30, tzinfo=IST)
    result = _register(events, fetched_at=close)
    assert result.added is True
    assert result.availability == "observed"
    assert result.available_time == event_time_for(DAY)


def test_an_ist_aware_fetch_at_the_bound_is_observed_at_that_instant(events):
    fetched = datetime(2024, 6, 5, 8, 0, tzinfo=IST)
    result = _register(events, fetched_at=fetched)
    assert result.availability == "observed"
    assert result.available_time == fetched == BOUND


def test_a_repeat_registration_reports_the_stored_times_not_the_recomputed_ones(events):
    """After a crash between the file item and the parsed item, a re-run must hand the stored times on."""
    first = _register(events, fetched_at=_utc(2024, 6, 4, 14, 0))  # observed, same evening
    assert first.availability == "observed"

    again = _register(events, fetched_at=_utc(2026, 11, 24, 9, 0))  # recomputed would be the bound, "assumed"

    assert again.added is False
    assert again.key == first.key
    assert again.available_time == first.available_time == _utc(2024, 6, 4, 14, 0)
    assert again.availability == "observed"
