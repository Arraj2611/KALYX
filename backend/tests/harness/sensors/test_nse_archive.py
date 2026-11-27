"""NseArchive: one trading day end to end, against a scripted transport. No network, no wall clock."""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from harness.sensors import nse_archive
from harness.sensors.nse_archive import MAX_ATTEMPTS, DayReport, DayStatus, FileOutcome, NseArchive
from harness.sensors.nse_archive_store import ArchiveStore, DayState
from harness.sensors.nse_catalog import IST, SMALL_KINDS, FileFormat, FileKind, formats_for, url_for
from harness.sensors.nse_fetch import Fetcher, RefusedError, Response
from harness.sensors.nse_parse import ParseError
from harness.store import EventStore, make_session_factory
from tests.harness.sensors.test_archive_store import (
    CASH_NEW_ROW,
    FNO_NEW_ROW,
    _UDIFF_HEADER,
    make_zip,
    valid_payloads,
)
from tests.harness.sensors.test_parse import INDEX_ROWS, TITLE, _index_text, _participant_text

DAY = date(2024, 7, 15)  # a Monday, new format only
OVERLAP_DAY = date(2024, 7, 1)  # both the new and the old format are published
ALL_KINDS = list(FileKind)

_ZIPS = {(kind, fmt): body for kind, fmt, body in valid_payloads() if kind in (FileKind.CASH, FileKind.FNO)}


def ist(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


def payload(kind: FileKind, fmt: FileFormat, day: date) -> bytes:
    """A valid synthetic file for any kind and format, with the day written into the small files."""
    if kind is FileKind.PARTICIPANT_OI:
        return _participant_text(title=TITLE.replace("Jun 03,2024", f"{day:%b %d,%Y}")).encode("utf-8")
    if kind is FileKind.INDEX_CLOSE:
        rows = [row.replace("28-06-2024", f"{day:%d-%m-%Y}") for row in INDEX_ROWS]
        return _index_text(rows=rows).encode("utf-8")
    if fmt is FileFormat.NEW:  # the new format's first data row carries the trading date, and it is checked
        row = (CASH_NEW_ROW if kind is FileKind.CASH else FNO_NEW_ROW).replace("2024-06-28", f"{day:%Y-%m-%d}")
        segment = "CM" if kind is FileKind.CASH else "FO"
        return make_zip(f"BhavCopy_NSE_{segment}_0_0_0_{day:%Y%m%d}_F_0000.csv", _UDIFF_HEADER + "\n" + row + "\n")
    return _ZIPS[(kind, fmt)]


class ScriptedTransport:
    """Per-URL scripted replies (the last one repeats). An unscripted URL fails the test: no stray requests."""

    def __init__(self) -> None:
        self.script: dict[str, list[Response]] = {}
        self.calls: list[str] = []

    def serve(self, url: str, *responses: Response) -> None:
        self.script[url] = list(responses)

    def serve_ok(self, day: date, *kinds: FileKind) -> None:
        for kind in kinds or ALL_KINDS:
            for fmt in formats_for(kind, day):
                self.serve(url_for(kind, fmt, day), Response(200, payload(kind, fmt, day)))

    def get(self, url: str) -> Response:
        self.calls.append(url)
        assert url in self.script, f"unexpected request for {url}"
        replies = self.script[url]
        return replies.pop(0) if len(replies) > 1 else replies[0]


class TestClock:
    """A clock a test may set to any moment (the fetch-day tests start at different dates)."""

    __test__ = False  # not a test class

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.queued: list[datetime] = []  # one-off reads returned before ``now`` (a clock that skews once)

    def __call__(self) -> datetime:
        return self.queued.pop(0) if self.queued else self.now

    def set(self, now: datetime) -> None:
        self.now = now


class Rig:
    def __init__(self, tmp_path: Path, now: datetime) -> None:
        self.transport = ScriptedTransport()
        self.clock = TestClock(now)
        self.store = ArchiveStore(tmp_path / "archive", make_session_factory("sqlite://"))
        self.events = EventStore(make_session_factory("sqlite://"))
        fetcher = Fetcher(self.transport, sleep=lambda seconds: None)
        self.archive = NseArchive(
            fetcher=fetcher, archive=self.store, events=self.events, clock=self.clock, grace_days=3
        )

    def state(self, kind: FileKind, fmt: FileFormat, day: date = DAY) -> DayState | None:
        row = self.store.get(kind, fmt, day)
        return row.state if row else None


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    # 07:30 IST the morning after DAY: the files are public, and DAY is inside the grace window
    return Rig(tmp_path, ist(2024, 7, 16, 7, 30))


def not_found() -> Response:
    return Response(404, b"")


def count(rig: Rig, kind: str) -> int:
    return rig.events.count(kind)


# ---- a normal day --------------------------------------------------------------------------------------------


def test_a_normal_day_fetches_registers_and_parses_all_kinds(rig: Rig):
    rig.transport.serve_ok(DAY)

    report = rig.archive.fetch_day(DAY)

    assert report == DayReport(
        DAY,
        DayStatus.COMPLETE,
        {"cash": "fetched", "fno": "fetched", "participant_oi": "fetched", "index_close": "fetched"},
    )
    assert len(rig.transport.calls) == 4
    for kind in ALL_KINDS:
        assert rig.state(kind, FileFormat.NEW if kind in (FileKind.CASH, FileKind.FNO) else FileFormat.PLAIN) is (
            DayState.FETCHED
        )
    assert count(rig, "nse_file") == 4
    assert count(rig, "participant_oi") == 1
    assert count(rig, "index_close") == 1
    assert rig.archive.day_status(DAY, date(2024, 7, 16)) is DayStatus.COMPLETE
    row = rig.store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert row.sha256 and row.path and Path(row.path).exists()


def test_the_read_only_attributes_are_exposed(rig: Rig):
    assert rig.archive.store is rig.store
    assert rig.archive.events is rig.events
    assert rig.archive.clock is rig.clock
    assert rig.archive.grace_days == 3
    assert isinstance(rig.archive.fetcher, Fetcher)
    with pytest.raises(AttributeError):
        rig.archive.grace_days = 5  # type: ignore[misc]


def test_held_files_are_not_fetched_again(rig: Rig):
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    rig.transport.calls.clear()

    report = rig.archive.fetch_day(DAY)

    assert rig.transport.calls == []
    assert report.status is DayStatus.COMPLETE
    assert set(report.kinds.values()) == {"held"}
    assert count(rig, "nse_file") == 4


def test_overlap_day_fetches_both_formats_and_is_complete_with_either(rig: Rig):
    rig.clock.set(ist(2024, 7, 2, 7, 30))
    rig.transport.serve_ok(OVERLAP_DAY)

    report = rig.archive.fetch_day(OVERLAP_DAY)

    assert sorted(rig.transport.calls) == sorted(
        [
            url_for(FileKind.CASH, FileFormat.NEW, OVERLAP_DAY),
            url_for(FileKind.CASH, FileFormat.OLD, OVERLAP_DAY),
            url_for(FileKind.FNO, FileFormat.NEW, OVERLAP_DAY),
            url_for(FileKind.FNO, FileFormat.OLD, OVERLAP_DAY),
            url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, OVERLAP_DAY),
            url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, OVERLAP_DAY),
        ]
    )
    assert report.status is DayStatus.COMPLETE

    # with only the old format fetched (the new one never published) the day is still complete
    for kind in (FileKind.CASH, FileKind.FNO):
        rig.store.mark(kind, FileFormat.NEW, OVERLAP_DAY, DayState.PENDING)
    assert rig.archive.day_status(OVERLAP_DAY, date(2024, 7, 2)) is DayStatus.COMPLETE


def test_overlap_day_with_only_the_new_format_published_is_complete(rig: Rig):
    rig.clock.set(ist(2024, 7, 2, 7, 30))
    rig.transport.serve_ok(OVERLAP_DAY)
    for kind in (FileKind.CASH, FileKind.FNO):
        rig.transport.serve(url_for(kind, FileFormat.OLD, OVERLAP_DAY), not_found())

    report = rig.archive.fetch_day(OVERLAP_DAY)

    assert report.status is DayStatus.COMPLETE
    assert rig.state(FileKind.CASH, FileFormat.OLD, OVERLAP_DAY) is DayState.PENDING  # inside the window
    assert report.kinds["cash"] == "fetched"


# ---- 404s and the grace window ---------------------------------------------------------------------------------


def test_404_inside_the_grace_window_stays_pending(rig: Rig):
    # one second before the window closes: DAY + 3 days, 00:00 IST, minus one second
    rig.clock.set(ist(2024, 7, 17, 23, 59, 59))
    rig.transport.serve_ok(DAY)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), not_found())
    rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY), not_found())

    report = rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.PENDING
    assert rig.state(FileKind.INDEX_CLOSE, FileFormat.PLAIN) is DayState.PENDING
    assert report.status is DayStatus.PENDING
    assert report.kinds["participant_oi"] == "pending"
    assert rig.store.get(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY).last_status == 404


def test_404_at_the_edge_of_the_window_is_absent(rig: Rig):
    rig.clock.set(ist(2024, 7, 18, 0, 0, 0))  # three whole days after DAY in IST
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), not_found())
    rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY), not_found())

    rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.ABSENT


def test_both_small_files_404_after_the_window_is_no_session(rig: Rig):
    rig.clock.set(ist(2024, 7, 19, 9, 0))
    for kind in ALL_KINDS:
        for fmt in formats_for(kind, DAY):
            rig.transport.serve(url_for(kind, fmt, DAY), not_found())

    report = rig.archive.fetch_day(DAY)

    assert report.status is DayStatus.NO_SESSION
    assert set(report.kinds.values()) == {"absent"}
    assert count(rig, "nse_file") == 0
    assert rig.archive.day_status(DAY, date(2024, 7, 19)) is DayStatus.NO_SESSION


def test_one_small_file_404_after_the_window_is_partial_not_no_session(rig: Rig):
    rig.clock.set(ist(2024, 7, 19, 9, 0))
    rig.transport.serve_ok(DAY)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), not_found())

    report = rig.archive.fetch_day(DAY)

    assert report.status is DayStatus.PARTIAL
    assert report.kinds["participant_oi"] == "absent"
    assert report.kinds["index_close"] == "fetched"


def test_a_transient_failure_is_pending_never_no_session(rig: Rig):
    rig.clock.set(ist(2024, 7, 25, 9, 0))  # long past the window: only a 404 may become absent
    for kind in ALL_KINDS:
        for fmt in formats_for(kind, DAY):
            rig.transport.serve(url_for(kind, fmt, DAY), Response(503, b""))

    report = rig.archive.fetch_day(DAY)

    assert report.status is DayStatus.PENDING
    assert set(report.kinds.values()) == {"pending"}
    for kind in ALL_KINDS:
        fmt = formats_for(kind, DAY)[0]
        assert rig.state(kind, fmt) is DayState.PENDING
    assert rig.store.get(FileKind.CASH, FileFormat.NEW, DAY).last_status == 503


# ---- bad payloads, registration and parse failures ---------------------------------------------------------------


def test_an_html_200_is_failed_and_nothing_is_registered(rig: Rig):
    html = Response(200, b"<html><body>Access Denied</body></html>")
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), html)

    report = rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FAILED
    assert "HTML" in rig.store.get(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY).last_detail
    assert report.kinds["participant_oi"] == "failed"
    assert not list((rig.store.root / "participant_oi").rglob("*.csv"))
    assert count(rig, "participant_oi") == 0
    assert count(rig, "nse_file") == 3  # the three good files only
    assert report.status is DayStatus.PENDING  # a failure inside the window is not final


def test_a_failed_file_past_the_window_with_others_fetched_is_partial(rig: Rig):
    rig.clock.set(ist(2024, 7, 19, 9, 0))
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), Response(200, b"<html></html>"))

    assert rig.archive.fetch_day(DAY).status is DayStatus.PARTIAL


def test_a_day_whose_close_is_after_the_clock_is_not_requested(rig: Rig):
    rig.clock.set(ist(2024, 7, 15, 15, 29, 59))  # one second before 15:30 IST on DAY
    rig.transport.serve_ok(DAY)
    seen: list[tuple] = []

    report = rig.archive.fetch_day(DAY, on_file=lambda *args: seen.append(args))

    assert rig.transport.calls == []
    assert rig.store.rows(DAY, DAY) == []  # nothing recorded: the day is simply not asked yet
    assert report.status is DayStatus.PENDING
    assert set(report.kinds.values()) == {"pending"}
    assert {outcome for _, _, outcome, _ in seen} == {FileOutcome.BEFORE_CLOSE}

    rig.clock.set(ist(2024, 7, 15, 15, 30))  # at the close it is asked
    assert rig.archive.fetch_day(DAY).status is DayStatus.COMPLETE
    assert len(rig.transport.calls) == 4


def test_a_fetch_whose_clock_reads_before_the_close_afterwards_is_failed_and_not_registered(rig: Rig):
    """The register-time guard stays: a clock that steps back during the request (skew) never stamps a file early."""
    rig.clock.set(ist(2024, 7, 15, 16, 0))  # after the close: the pre-request check passes
    rig.transport.serve_ok(DAY)
    real_get = rig.transport.get

    def skewed_get(url: str) -> Response:
        rig.clock.queued.append(ist(2024, 7, 15, 12, 0))  # the next read, right after the request, is skewed back
        return real_get(url)

    rig.transport.get = skewed_get  # type: ignore[method-assign]

    report = rig.archive.fetch_day(DAY)

    assert set(report.kinds.values()) == {"failed"}
    assert count(rig, "nse_file") == 0
    assert count(rig, "participant_oi") == 0
    assert "close" in rig.store.get(FileKind.CASH, FileFormat.NEW, DAY).last_detail


def test_a_parse_failure_keeps_the_file_marks_failed_and_registers_no_parsed_item(rig: Rig):
    bad_rows = {"Client": [1] * 13 + ["x"]}  # valid title and header, an unreadable number
    bad = _participant_text(
        title=TITLE.replace("Jun 03,2024", f"{DAY:%b %d,%Y}"), rows=bad_rows
    ).encode("utf-8")
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), Response(200, bad))

    report = rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FAILED
    assert report.kinds["participant_oi"] == "failed"
    assert rig.store.get(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY).last_detail
    assert len(list((rig.store.root / "participant_oi").rglob("*.csv"))) == 1  # raw file kept
    assert count(rig, "nse_file") == 4  # its file item is kept too
    assert count(rig, "participant_oi") == 0
    assert count(rig, "index_close") == 1


def test_a_parsed_trading_date_that_disagrees_with_the_day_is_failed(rig: Rig):
    wrong = _participant_text().encode("utf-8")  # title says Jun 03, 2024
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), Response(200, wrong))

    rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FAILED
    assert count(rig, "participant_oi") == 0


# ---- refusal -----------------------------------------------------------------------------------------------------


def test_a_refusal_propagates_and_marks_nothing_complete(rig: Rig):
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), Response(429, b""))

    with pytest.raises(RefusedError):
        rig.archive.fetch_day(DAY)

    assert rig.state(FileKind.CASH, FileFormat.NEW) is DayState.FETCHED
    assert rig.state(FileKind.FNO, FileFormat.NEW) is DayState.FETCHED
    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is None
    assert rig.state(FileKind.INDEX_CLOSE, FileFormat.PLAIN) is None
    assert rig.archive.day_status(DAY, date(2024, 7, 16)) is DayStatus.PENDING


# ---- day_status from the manifest only ---------------------------------------------------------------------------


def test_a_day_with_no_manifest_rows_is_pending(rig: Rig):
    assert rig.archive.day_status(DAY, date(2024, 12, 31)) is DayStatus.PENDING
    assert rig.transport.calls == []


def test_a_failed_row_that_still_points_at_an_older_good_file_is_not_fetched(rig: Rig):
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    # a later, worse attempt: the row keeps its sha256 and path pointer but its state is FAILED
    rig.store.mark(FileKind.CASH, FileFormat.NEW, DAY, DayState.FAILED, detail="bad revision")
    row = rig.store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert row.sha256 and row.path

    assert rig.archive.day_status(DAY, date(2024, 7, 30)) is DayStatus.PARTIAL
    assert rig.archive.day_status(DAY, date(2024, 7, 16)) is DayStatus.PENDING

    rig.transport.calls.clear()
    rig.archive.fetch_day(DAY)  # the FAILED row is fetched again; the other kinds are held
    assert rig.transport.calls == [url_for(FileKind.CASH, FileFormat.NEW, DAY)]


def test_an_absent_row_that_still_points_at_a_file_does_not_make_the_kind_fetched(rig: Rig):
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    for kind in (FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE):
        rig.store.mark(kind, FileFormat.PLAIN, DAY, DayState.ABSENT)
    for kind in (FileKind.CASH, FileKind.FNO):
        rig.store.mark(kind, FileFormat.NEW, DAY, DayState.ABSENT)

    assert rig.archive.day_status(DAY, date(2024, 7, 30)) is DayStatus.NO_SESSION


def test_overlap_aggregation_across_formats(rig: Rig):
    day, late = OVERLAP_DAY, date(2024, 7, 30)
    for kind in (FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE):
        rig.store.mark(kind, FileFormat.PLAIN, day, DayState.FETCHED)
    # fno: one format FETCHED, the other FAILED -> fetched
    rig.store.mark(FileKind.FNO, FileFormat.NEW, day, DayState.FETCHED)
    rig.store.mark(FileKind.FNO, FileFormat.OLD, day, DayState.FAILED)
    # cash: one ABSENT, the other still unseen -> not absent, not failed: pending
    rig.store.mark(FileKind.CASH, FileFormat.NEW, day, DayState.ABSENT)
    assert rig.archive.day_status(day, late) is DayStatus.PENDING

    # cash: every format ABSENT past the window -> absent, so partial
    rig.store.mark(FileKind.CASH, FileFormat.OLD, day, DayState.ABSENT)
    assert rig.archive.day_status(day, late) is DayStatus.PARTIAL

    # cash: any FAILED and none FETCHED -> failed, also partial
    rig.store.mark(FileKind.CASH, FileFormat.OLD, day, DayState.FAILED)
    assert rig.archive.day_status(day, late) is DayStatus.PARTIAL

    # cash: any FETCHED wins over a failed sibling -> complete
    rig.store.mark(FileKind.CASH, FileFormat.OLD, day, DayState.FETCHED)
    assert rig.archive.day_status(day, late) is DayStatus.COMPLETE


def test_fetched_at_is_read_after_each_fetch(tmp_path: Path):
    """Each request moves the clock to its own distinct moment; every file's fetched_at is its own request's."""
    rig = Rig(tmp_path, ist(2024, 7, 16, 7, 0))
    rig.transport.serve_ok(DAY)
    real_get = rig.transport.get
    set_during: dict[str, datetime] = {}

    def slow_get(url: str) -> Response:
        moment = ist(2024, 7, 16, 7, 10 + len(rig.transport.calls))  # the call count depends on the request index
        rig.clock.set(moment)
        set_during[url] = moment
        return real_get(url)

    rig.transport.get = slow_get  # type: ignore[method-assign]

    rig.archive.fetch_day(DAY)

    assert len(set(set_during.values())) == 4
    for kind in ALL_KINDS:
        fmt = FileFormat.NEW if kind in (FileKind.CASH, FileKind.FNO) else FileFormat.PLAIN
        item = rig.events.latest("nse_file", ist(2024, 7, 17), key_prefix=f"{kind.value}|")
        assert item.payload["fetched_at"] == set_during[url_for(kind, fmt, DAY)].isoformat(), kind


def test_a_pre_close_fetch_leaves_nothing_behind_and_the_real_file_registers_cleanly_later(rig: Rig):
    rig.clock.set(ist(2024, 7, 15, 16, 0))  # after the close, but the clock steps back during each request
    rig.transport.serve_ok(DAY)
    real_get = rig.transport.get

    def skewed_get(url: str) -> Response:
        rig.clock.queued.append(ist(2024, 7, 15, 12, 0))
        return real_get(url)

    rig.transport.get = skewed_get  # type: ignore[method-assign]
    first = rig.archive.fetch_day(DAY)
    rig.transport.get = real_get  # type: ignore[method-assign]

    assert set(first.kinds.values()) == {"failed"}
    detail = rig.store.get(FileKind.CASH, FileFormat.NEW, DAY).last_detail
    assert "cash" in detail and "new" in detail and "2024-07-15" in detail and "close" in detail
    assert not [p for p in rig.store.root.rglob("*") if p.is_file()]  # nothing saved under the archive root
    assert count(rig, "nse_file") == 0
    assert count(rig, "participant_oi") == 0
    assert count(rig, "index_close") == 0

    rig.clock.set(ist(2024, 7, 20, 9, 0))  # long after the bound (08:00 IST on 2024-07-16): the bound wins
    second = rig.archive.fetch_day(DAY)

    assert second.status is DayStatus.COMPLETE
    assert count(rig, "nse_file") == 4
    for kind in ALL_KINDS:
        item = rig.events.latest("nse_file", ist(2024, 7, 21), key_prefix=f"{kind.value}|")
        assert item.payload["availability"] == "assumed", kind
        assert item.available_time == ist(2024, 7, 16, 8, 0).astimezone(timezone.utc), kind
        assert Path(item.payload["path"]).parent == (rig.store.root / kind.value / "2024"), kind  # base slot
    cash = rig.store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert Path(cash.path).name == "BhavCopy_NSE_CM_0_0_0_20240715_F_0000.csv.zip"  # the base slot, not a revision


# ---- day status when nothing was fetched -----------------------------------------------------------------------------

LATE = date(2024, 7, 30)  # past the grace window for DAY
EARLY = date(2024, 7, 16)  # inside it


def mark_all(rig: Rig, state: DayState, kinds=None, status: int | None = None) -> None:
    for kind in kinds or ALL_KINDS:
        for fmt in formats_for(kind, DAY):
            rig.store.mark(kind, fmt, DAY, state, status=status)


def test_all_kinds_failed_past_the_window_is_failed(rig: Rig):
    mark_all(rig, DayState.FAILED)
    assert rig.archive.day_status(DAY, LATE) is DayStatus.FAILED
    assert rig.archive.day_status(DAY, EARLY) is DayStatus.PENDING


def test_small_kinds_absent_with_cash_failed_past_the_window_is_failed_not_no_session(rig: Rig):
    mark_all(rig, DayState.ABSENT, SMALL_KINDS)
    mark_all(rig, DayState.FAILED, [FileKind.CASH])
    assert rig.archive.day_status(DAY, LATE) is DayStatus.FAILED
    assert rig.archive.day_status(DAY, EARLY) is DayStatus.PENDING


def test_small_kinds_absent_with_cash_absent_and_fno_pending_on_a_404_is_still_no_session(rig: Rig):
    mark_all(rig, DayState.ABSENT, SMALL_KINDS)
    mark_all(rig, DayState.ABSENT, [FileKind.CASH])
    mark_all(rig, DayState.PENDING, [FileKind.FNO], status=404)
    assert rig.archive.day_status(DAY, LATE) is DayStatus.NO_SESSION


@pytest.mark.parametrize("status", [503, 200, None], ids=["server-error", "unknown-ok", "no-response"])
def test_a_file_pending_for_any_reason_but_a_404_keeps_the_day_from_being_a_holiday(status, rig: Rig):
    # the small files can 404 while the archive fails to serve the big ones: that is not proof of a closed market
    mark_all(rig, DayState.ABSENT, SMALL_KINDS)
    mark_all(rig, DayState.ABSENT, [FileKind.CASH])
    mark_all(rig, DayState.PENDING, [FileKind.FNO], status=status)
    assert rig.archive.day_status(DAY, LATE) is DayStatus.PENDING


def test_one_kind_fetched_and_one_failed_past_the_window_is_partial(rig: Rig):
    mark_all(rig, DayState.FETCHED, [FileKind.CASH])
    mark_all(rig, DayState.FAILED, [FileKind.FNO])
    assert rig.archive.day_status(DAY, LATE) is DayStatus.PARTIAL


# ---- per-file outcomes -------------------------------------------------------------------------------------------

PAST = ist(2024, 7, 25, 9, 0)  # long past the grace window for DAY
FAR = datetime(9999, 12, 31, tzinfo=timezone.utc)
OI_URL = url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY)


def test_each_file_outcome_is_reported_to_the_observer(rig: Rig):
    rig.clock.set(PAST)
    rig.transport.serve_ok(DAY, FileKind.CASH)
    rig.transport.serve(url_for(FileKind.FNO, FileFormat.NEW, DAY), Response(503, b""))
    rig.transport.serve(OI_URL, not_found())
    rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY), Response(200, b"<html></html>"))
    seen: list[tuple] = []

    rig.archive.fetch_day(DAY, on_file=lambda kind, fmt, outcome, detail: seen.append((kind, outcome, detail)))

    assert [(kind, outcome) for kind, outcome, _ in seen] == [
        (FileKind.CASH, FileOutcome.FETCHED),
        (FileKind.FNO, FileOutcome.TRANSIENT),
        (FileKind.PARTICIPANT_OI, FileOutcome.NOT_FOUND),
        (FileKind.INDEX_CLOSE, FileOutcome.INVALID),
    ]
    assert "503" in seen[1][2] and url_for(FileKind.FNO, FileFormat.NEW, DAY) in seen[1][2]

    seen.clear()
    rig.archive.fetch_day(DAY, on_file=lambda kind, fmt, outcome, detail: seen.append((kind, outcome, detail)))
    assert seen[0][:2] == (FileKind.CASH, FileOutcome.HELD)


# ---- a held file that failed parsing is re-parsed from disk, not downloaded again ---------------------------------


def broken_parser(body: bytes, *, filename: str) -> dict:
    raise ParseError(f"{filename}: the parser is broken")


def fail_parsing_once(rig: Rig, monkeypatch) -> None:
    """Fetch DAY (07:30 IST the morning after: observed) with a broken participant OI parser, then fix the parser."""
    monkeypatch.setitem(nse_archive._PARSERS, FileKind.PARTICIPANT_OI, broken_parser)
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    monkeypatch.undo()
    rig.transport.calls.clear()


def test_a_parse_failure_records_the_held_files_hash_and_path(rig: Rig, monkeypatch):
    fail_parsing_once(rig, monkeypatch)

    row = rig.store.get(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY)
    assert row.state is DayState.FAILED
    assert row.sha256 == hashlib.sha256(payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY)).hexdigest()
    assert Path(row.path).is_file()


def test_a_held_file_that_failed_parsing_is_re_parsed_from_disk_with_the_file_items_times(rig: Rig, monkeypatch):
    fail_parsing_once(rig, monkeypatch)
    file_item = rig.events.latest("nse_file", FAR, key_prefix="participant_oi|")
    rig.clock.set(PAST)  # the re-parse happens long after the file was fetched
    seen: list[tuple] = []

    report = rig.archive.fetch_day(DAY, on_file=lambda *args: seen.append(args[:3]))

    assert rig.transport.calls == []  # no request: the held bytes are parsed again
    assert report.status is DayStatus.COMPLETE
    [item] = rig.events.as_of(FAR, kinds=["participant_oi"])
    # point in time: the parsed item is never available earlier (or later) than the stored file item says
    assert item.available_time == file_item.available_time == ist(2024, 7, 16, 7, 30)
    assert item.payload["file_key"] == file_item.key
    assert (FileKind.PARTICIPANT_OI, FileFormat.PLAIN, FileOutcome.REPARSED) in seen
    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FETCHED
    assert count(rig, "nse_file") == 4


def test_a_re_parse_that_still_fails_makes_no_request_and_is_never_capped(rig: Rig, monkeypatch):
    monkeypatch.setitem(nse_archive._PARSERS, FileKind.PARTICIPANT_OI, broken_parser)
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    rig.clock.set(PAST)
    rig.transport.calls.clear()

    for _ in range(MAX_ATTEMPTS + 1):
        report = rig.archive.fetch_day(DAY)

    assert rig.transport.calls == []
    assert report.status is DayStatus.PARTIAL
    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FAILED
    monkeypatch.undo()
    assert rig.archive.fetch_day(DAY).status is DayStatus.COMPLETE  # still re-parsed, past any attempt cap
    assert rig.transport.calls == []


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_missing_or_changed_held_file_falls_back_to_fetching(rig: Rig, monkeypatch, damage: str):
    fail_parsing_once(rig, monkeypatch)
    path = Path(rig.store.get(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY).path)
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"not the bytes that were hashed")

    rig.archive.fetch_day(DAY)

    assert rig.transport.calls == [OI_URL]
    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.FETCHED
    assert count(rig, "participant_oi") == 1


# ---- the attempts cap --------------------------------------------------------------------------------------------


def test_a_failed_row_without_a_held_file_past_the_window_is_skipped_once_attempts_reach_the_cap(rig: Rig):
    rig.clock.set(PAST)
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(OI_URL, Response(200, b"<html>maintenance</html>"))
    for _ in range(MAX_ATTEMPTS):
        rig.archive.fetch_day(DAY)
    assert rig.transport.calls.count(OI_URL) == MAX_ATTEMPTS
    rig.transport.calls.clear()
    seen: list[tuple] = []

    report = rig.archive.fetch_day(DAY, on_file=lambda *args: seen.append(args[:3]))

    assert rig.transport.calls == []
    assert (FileKind.PARTICIPANT_OI, FileFormat.PLAIN, FileOutcome.CAPPED) in seen
    assert report.status is DayStatus.PARTIAL  # still a gap, never a holiday
    assert rig.archive.is_capped(rig.store.get(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY), PAST.date())

    rig.archive.fetch_day(DAY, retry_failed=True)
    assert rig.transport.calls == [OI_URL]


def test_an_absent_row_past_the_window_is_capped_too(rig: Rig):
    rig.clock.set(PAST)
    rig.transport.serve_ok(DAY, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(OI_URL, not_found())
    for _ in range(MAX_ATTEMPTS + 2):
        rig.archive.fetch_day(DAY)

    assert rig.transport.calls.count(OI_URL) == MAX_ATTEMPTS
    assert rig.state(FileKind.PARTICIPANT_OI, FileFormat.PLAIN) is DayState.ABSENT


def test_pending_rows_and_rows_inside_the_window_are_never_capped(rig: Rig):
    rig.clock.set(PAST)
    for _ in range(MAX_ATTEMPTS * 2):  # many transient failures: still pending, still retried
        rig.store.mark(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, DAY, DayState.PENDING, status=503)
    rig.transport.serve_ok(DAY)
    rig.archive.fetch_day(DAY)
    assert OI_URL in rig.transport.calls

    recent = date(2024, 7, 24)  # inside the window on PAST's date
    for _ in range(MAX_ATTEMPTS * 2):
        rig.store.mark(FileKind.CASH, FileFormat.NEW, recent, DayState.FAILED, status=200, detail="html")
    rig.transport.serve_ok(recent)
    rig.archive.fetch_day(recent)
    assert url_for(FileKind.CASH, FileFormat.NEW, recent) in rig.transport.calls
