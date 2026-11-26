"""NseArchive: one trading day end to end, against a scripted transport. No network, no wall clock."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from harness.sensors.nse_archive import DayReport, DayStatus, NseArchive
from harness.sensors.nse_archive_store import ArchiveStore, DayState
from harness.sensors.nse_catalog import IST, SMALL_KINDS, FileFormat, FileKind, formats_for, url_for
from harness.sensors.nse_fetch import Fetcher, RefusedError, Response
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

    def __call__(self) -> datetime:
        return self.now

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


def test_a_fetch_before_the_days_close_is_failed_and_not_registered(rig: Rig):
    rig.clock.set(ist(2024, 7, 15, 12, 0))  # before 15:30 IST on DAY
    rig.transport.serve_ok(DAY)

    report = rig.archive.fetch_day(DAY)

    assert set(report.kinds.values()) == {"failed"}
    assert report.status is DayStatus.PENDING
    assert count(rig, "nse_file") == 0
    assert count(rig, "participant_oi") == 0
    assert count(rig, "index_close") == 0
    detail = rig.store.get(FileKind.CASH, FileFormat.NEW, DAY).last_detail
    assert "close" in detail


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
    rig.clock.set(ist(2024, 7, 15, 12, 0))  # before the 15:30 IST close
    rig.transport.serve_ok(DAY)

    first = rig.archive.fetch_day(DAY)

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


def mark_all(rig: Rig, state: DayState, kinds=None) -> None:
    for kind in kinds or ALL_KINDS:
        for fmt in formats_for(kind, DAY):
            rig.store.mark(kind, fmt, DAY, state)


def test_all_kinds_failed_past_the_window_is_failed(rig: Rig):
    mark_all(rig, DayState.FAILED)
    assert rig.archive.day_status(DAY, LATE) is DayStatus.FAILED
    assert rig.archive.day_status(DAY, EARLY) is DayStatus.PENDING


def test_small_kinds_absent_with_cash_failed_past_the_window_is_failed_not_no_session(rig: Rig):
    mark_all(rig, DayState.ABSENT, SMALL_KINDS)
    mark_all(rig, DayState.FAILED, [FileKind.CASH])
    assert rig.archive.day_status(DAY, LATE) is DayStatus.FAILED
    assert rig.archive.day_status(DAY, EARLY) is DayStatus.PENDING


def test_small_kinds_absent_with_cash_and_fno_absent_or_pending_is_still_no_session(rig: Rig):
    mark_all(rig, DayState.ABSENT, SMALL_KINDS)
    mark_all(rig, DayState.ABSENT, [FileKind.CASH])
    mark_all(rig, DayState.PENDING, [FileKind.FNO])
    assert rig.archive.day_status(DAY, LATE) is DayStatus.NO_SESSION


def test_one_kind_fetched_and_one_failed_past_the_window_is_partial(rig: Rig):
    mark_all(rig, DayState.FETCHED, [FileKind.CASH])
    mark_all(rig, DayState.FAILED, [FileKind.FNO])
    assert rig.archive.day_status(DAY, LATE) is DayStatus.PARTIAL
