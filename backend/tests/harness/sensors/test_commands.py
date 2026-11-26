"""backfill, daily, verify and status against a scripted transport. No network, no wall clock."""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from harness.sensors.nse_archive import MAX_ATTEMPTS, DayReport, DayStatus, FileOutcome
from harness.sensors.nse_archive_store import DayState
from harness.sensors.nse_catalog import SMALL_KINDS, FileFormat, FileKind, formats_for, url_for
from harness.sensors.nse_commands import (
    DEFAULT_MAX_NO_SESSION_STREAK,
    MAX_CONSECUTIVE_FAILURES,
    MAX_FORMAT_FAILURE_DAYS,
    Revision,
    RunSummary,
    StatusReport,
    VerifyResult,
    _Breaker,
    _Tripped,
    backfill,
    daily,
    status,
    verify,
)
from harness.sensors.nse_fetch import Response
from harness.sensors.nse_register import register_file
from tests.harness.sensors.test_archive_store import CASH_NEW_ROW, _UDIFF_HEADER, make_zip
from tests.harness.sensors.test_nse_archive import ALL_KINDS, Rig, ist, not_found, payload

MON, TUE, WED = date(2024, 7, 15), date(2024, 7, 16), date(2024, 7, 17)
SAT, SUN = date(2024, 7, 13), date(2024, 7, 14)
FAR = datetime(9999, 12, 31, tzinfo=timezone.utc)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    # 07:30 IST on Thursday 2024-07-18: MON is past the 3-day grace window, TUE and WED are inside it
    return Rig(tmp_path, ist(2024, 7, 18, 7, 30))


TODAY = date(2024, 7, 18)


def urls(day: date, *kinds: FileKind) -> list[str]:
    return [url_for(kind, fmt, day) for kind in (kinds or ALL_KINDS) for fmt in formats_for(kind, day)]


def serve_missing(rig: Rig, day: date) -> None:
    for url in urls(day):
        rig.transport.serve(url, not_found())


def serve_html(rig: Rig, day: date) -> None:
    for url in urls(day):
        rig.transport.serve(url, Response(200, b"<html>Access Denied</html>"))


def revised_bytes(kind: FileKind, fmt: FileFormat, day: date) -> bytes:
    """A still-valid file whose bytes differ from ``payload``."""
    if kind is FileKind.INDEX_CLOSE:
        return payload(kind, fmt, day).replace(b"24010.6", b"24011.6")
    assert kind is FileKind.CASH and fmt is FileFormat.NEW
    row = CASH_NEW_ROW.replace("2024-06-28", f"{day:%Y-%m-%d}")
    text = _UDIFF_HEADER + "\n" + row + "\n" + row.replace("VISHNUINFR", "OTHER") + "\n"
    return make_zip(f"BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv", text)


def parsed(rig: Rig, kind: str):
    return rig.events.as_of(FAR, kinds=[kind])


# ---- backfill ---------------------------------------------------------------------------------------------------


def test_backfill_fetches_each_weekday_once_and_skips_weekends(rig: Rig):
    for day in (MON, TUE, WED):
        rig.transport.serve_ok(day)
    seen: list[DayReport] = []

    summary = backfill(rig.archive, SAT, WED, today=TODAY, progress=seen.append)

    assert summary == RunSummary(
        days_processed=3, complete=3, no_session=0, partial=0, failed=0, pending=0,
        stopped_by_refusal=False, message=summary.message,
    )
    assert [r.day for r in seen] == [MON, TUE, WED]
    assert sorted(rig.transport.calls) == sorted(urls(MON) + urls(TUE) + urls(WED))
    assert rig.events.count("nse_file") == 12
    assert rig.events.count("participant_oi") == 3
    assert rig.events.count("index_close") == 3


def test_rerunning_backfill_makes_no_requests_and_adds_no_items(rig: Rig):
    for day in (MON, TUE, WED):
        rig.transport.serve_ok(day)
    backfill(rig.archive, MON, WED, today=TODAY)
    before = {k: rig.events.count(k) for k in ("nse_file", "participant_oi", "index_close")}
    rig.transport.calls.clear()
    seen: list[DayReport] = []

    summary = backfill(rig.archive, MON, WED, today=TODAY, progress=seen.append)

    assert rig.transport.calls == []
    assert seen == []
    assert summary.days_processed == 0 and not summary.stopped_by_refusal
    assert {k: rig.events.count(k) for k in before} == before


def test_backfill_resumes_after_a_refusal_midway(rig: Rig):
    rig.transport.serve_ok(MON)
    rig.transport.serve_ok(TUE, FileKind.CASH, FileKind.FNO)
    refused = url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE)
    rig.transport.serve(refused, Response(429, b""))

    first = backfill(rig.archive, MON, WED, today=TODAY)

    assert first.stopped_by_refusal is True
    assert first.days_processed == 1 and first.complete == 1
    assert "2024-07-16" in first.message and refused in first.message
    assert rig.archive.day_status(MON, TODAY) is DayStatus.COMPLETE
    assert rig.archive.day_status(TUE, TODAY) is DayStatus.PENDING  # cash and fno held, the rest not decided
    assert rig.transport.calls[-3:] == [refused] * 3  # the fetcher's own bounded retries, then it stopped

    rig.transport.serve_ok(TUE)
    rig.transport.serve_ok(WED)
    rig.transport.calls.clear()
    second = backfill(rig.archive, MON, WED, today=TODAY)

    assert not second.stopped_by_refusal
    assert second.days_processed == 2 and second.complete == 2
    assert sorted(rig.transport.calls) == sorted(
        urls(TUE, FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE) + urls(WED)
    )  # only what was still missing
    assert rig.events.count("nse_file") == 12  # one item per distinct file, no duplicates
    assert rig.events.count("participant_oi") == 3
    assert rig.events.count("index_close") == 3


def test_a_refusal_on_the_first_file_still_returns_a_summary(rig: Rig):
    for url in urls(MON):
        rig.transport.serve(url, Response(403, b""))

    summary = backfill(rig.archive, MON, WED, today=TODAY)

    assert summary.stopped_by_refusal is True
    assert summary.days_processed == 0
    assert "2024-07-15" in summary.message


def test_backfill_reports_no_session_for_a_weekday_holiday_pair_of_404s_past_the_window(rig: Rig):
    serve_missing(rig, MON)  # 3 days old: past the grace window

    summary = backfill(rig.archive, MON, MON, today=TODAY)

    assert summary.days_processed == 1 and summary.no_session == 1
    assert rig.archive.day_status(MON, TODAY) is DayStatus.NO_SESSION
    assert len(rig.transport.calls) == 4

    rig.transport.calls.clear()
    again = backfill(rig.archive, MON, MON, today=TODAY)  # a holiday is not asked about again
    assert rig.transport.calls == []
    assert again.days_processed == 0


def test_backfill_counts_each_final_status(rig: Rig):
    rig.transport.serve_ok(MON, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)  # partial: participant 404, past window
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON), not_found())
    rig.transport.serve_ok(TUE)  # complete
    for url in urls(WED):  # nothing published yet, inside the window: pending
        rig.transport.serve(url, not_found())

    summary = backfill(rig.archive, MON, WED, today=TODAY)

    assert (summary.complete, summary.partial, summary.pending, summary.no_session, summary.failed) == (1, 1, 1, 0, 0)
    assert summary.days_processed == 3


def test_a_failed_day_is_reprocessed_not_skipped_and_never_looks_like_a_holiday(rig: Rig):
    serve_html(rig, MON)  # every file keeps failing validation; past the window

    first = backfill(rig.archive, MON, MON, today=TODAY)

    assert first.failed == 1 and first.no_session == 0 and first.pending == 0
    assert rig.archive.day_status(MON, TODAY) is DayStatus.FAILED

    rig.transport.serve_ok(MON)  # the archive is fixed
    rig.transport.calls.clear()
    second = backfill(rig.archive, MON, MON, today=TODAY)

    assert len(rig.transport.calls) == 4  # FAILED is re-processed
    assert second.complete == 1 and second.failed == 0


def test_a_partial_day_is_reprocessed_and_a_pending_day_too(rig: Rig):
    rig.transport.serve_ok(MON, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON), not_found())
    backfill(rig.archive, MON, MON, today=TODAY)
    assert rig.archive.day_status(MON, TODAY) is DayStatus.PARTIAL
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON), Response(200, payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON)))
    rig.transport.calls.clear()

    summary = backfill(rig.archive, MON, MON, today=TODAY)

    assert rig.transport.calls == [url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON)]
    assert summary.complete == 1


def test_a_rerun_after_a_crash_between_the_file_item_and_the_parsed_item_keeps_the_stored_times(rig: Rig):
    """The file item was registered (observed, the evening after) but the run died before the parsed item."""
    rig.clock.set(ist(2024, 7, 16, 7, 30))
    body = payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON)
    saved = rig.store.save_file(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON, body)
    registered = register_file(
        rig.events, saved, kind=FileKind.PARTICIPANT_OI, fmt=FileFormat.PLAIN, day=MON,
        url=url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON), fetched_at=rig.clock(),
    )
    assert registered.availability == "observed"
    assert parsed(rig, "participant_oi") == []

    rig.clock.set(ist(2024, 7, 18, 7, 30))  # the re-run happens well past the 08:00 IST bound
    rig.transport.serve_ok(MON)
    backfill(rig.archive, MON, MON, today=TODAY)

    [item] = parsed(rig, "participant_oi")
    assert item.available_time == ist(2024, 7, 16, 7, 30)  # the file item's time, not the recomputed bound
    file_item = rig.events.latest("nse_file", FAR, key_prefix="participant_oi|")
    assert item.available_time == file_item.available_time
    assert rig.events.count("nse_file") == 4


# ---- daily ------------------------------------------------------------------------------------------------------


def test_daily_catches_up_a_missed_evening(rig: Rig):
    rig.clock.set(ist(2024, 7, 15, 20, 0))
    rig.transport.serve_ok(MON)
    daily(rig.archive, today=MON, lookback_days=2)  # Monday evening: fetched
    rig.clock.set(ist(2024, 7, 17, 20, 0))  # Tuesday's run never happened; it is Wednesday evening
    rig.transport.serve_ok(TUE)
    rig.transport.serve_ok(WED)
    rig.transport.calls.clear()

    summary = daily(rig.archive, today=WED, lookback_days=2)

    assert sorted(rig.transport.calls) == sorted(urls(TUE) + urls(WED))  # MON is complete: not asked again
    assert summary.days_processed == 2 and summary.complete == 2


def test_daily_retries_pending_days_inside_the_window(rig: Rig):
    rig.clock.set(ist(2024, 7, 16, 20, 0))
    rig.transport.serve_ok(TUE, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE), not_found())

    first = daily(rig.archive, today=TUE, lookback_days=0)

    assert first.pending == 1 and first.complete == 0

    rig.transport.serve(
        url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE),
        Response(200, payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE)),
    )
    rig.transport.calls.clear()
    second = daily(rig.archive, today=TUE, lookback_days=0)

    assert rig.transport.calls == [url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE)]
    assert second.complete == 1 and second.pending == 0


def test_daily_looks_back_seven_days_by_default_and_skips_holidays_it_already_knows(rig: Rig):
    rig.clock.set(ist(2024, 7, 17, 20, 0))
    for day in (date(2024, 7, 10), date(2024, 7, 11), date(2024, 7, 12)):
        serve_missing(rig, day)  # holidays well past the window
    for day in (MON, TUE, WED):
        rig.transport.serve_ok(day)

    summary = daily(rig.archive, today=WED)

    assert summary.days_processed == 6  # 07-10 (today minus 7) .. 07-17, weekdays only
    assert summary.no_session == 3 and summary.complete == 3
    assert not any("20240709" in url or "09JUL2024" in url for url in rig.transport.calls)
    rig.transport.calls.clear()

    again = daily(rig.archive, today=WED)

    assert rig.transport.calls == []  # nothing to do
    assert again.days_processed == 0


def test_daily_stops_on_refusal_without_raising(rig: Rig):
    for url in urls(TUE):
        rig.transport.serve(url, Response(429, b""))

    summary = daily(rig.archive, today=TUE, lookback_days=0)

    assert summary.stopped_by_refusal is True
    assert "2024-07-16" in summary.message


# ---- verify -----------------------------------------------------------------------------------------------------


def seeded(rig: Rig) -> None:
    for day in (MON, TUE, WED):
        rig.transport.serve_ok(day)
    backfill(rig.archive, MON, WED, today=TODAY)
    rig.transport.calls.clear()


def test_verify_registers_a_revision_when_bytes_differ_and_nothing_when_identical(rig: Rig):
    seeded(rig)
    files_before = rig.events.count("nse_file")

    same = verify(rig.archive, today=WED, days=1)

    assert same == VerifyResult(revisions=[], checked=4, problems=[], stopped_by_refusal=False, message=same.message)
    assert sorted(rig.transport.calls) == sorted(urls(WED))
    assert rig.events.count("nse_file") == files_before
    assert rig.events.count("index_close") == 3

    # the archive now serves different bytes for two of Wednesday's files
    old_cash = rig.store.get(FileKind.CASH, FileFormat.NEW, WED).sha256
    old_index = rig.store.get(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED).sha256
    new_cash = revised_bytes(FileKind.CASH, FileFormat.NEW, WED)
    new_index = revised_bytes(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED)
    rig.transport.serve(url_for(FileKind.CASH, FileFormat.NEW, WED), Response(200, new_cash))
    rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED), Response(200, new_index))
    rig.clock.set(ist(2024, 7, 20, 9, 0))

    result = verify(rig.archive, today=WED, days=1)

    assert result.revisions == [
        Revision("cash", "new", WED, old_cash, hashlib.sha256(new_cash).hexdigest()),
        Revision("index_close", "plain", WED, old_index, hashlib.sha256(new_index).hexdigest()),
    ]
    assert not result.stopped_by_refusal and result.problems == []
    assert rig.events.count("nse_file") == files_before + 2
    # the revisions are observed at the moment verify saw them, not clamped back to the original bound
    for kind, sha in (("cash", result.revisions[0].new_sha256), ("index_close", result.revisions[1].new_sha256)):
        item = rig.events.latest("nse_file", FAR, key_prefix=f"{kind}|")
        assert item.key.endswith(sha[:16])
        assert item.available_time == ist(2024, 7, 20, 9, 0) and item.payload["availability"] == "observed"
    # a small kind's revision is re-parsed: a second parsed item keyed by the new hash
    assert rig.events.count("index_close") == 4
    new_item = rig.events.latest("index_close", FAR)
    assert new_item.key == f"{WED:%Y-%m-%d}|{result.revisions[1].new_sha256[:16]}"
    assert new_item.available_time == ist(2024, 7, 20, 9, 0)
    assert new_item.payload["file_key"].endswith(result.revisions[1].new_sha256[:16])
    # the manifest rows are still FETCHED (a revision never downgrades a day) and now point at the newest bytes
    for kind, fmt, sha in (
        (FileKind.CASH, FileFormat.NEW, result.revisions[0].new_sha256),
        (FileKind.INDEX_CLOSE, FileFormat.PLAIN, result.revisions[1].new_sha256),
    ):
        row = rig.store.get(kind, fmt, WED)
        assert row.state is DayState.FETCHED and row.sha256 == sha
    assert rig.archive.day_status(WED, TODAY) is DayStatus.COMPLETE

    rig.transport.calls.clear()
    again = verify(rig.archive, today=WED, days=1)  # the same revised bytes are not a new revision
    assert again.revisions == []
    assert rig.events.count("nse_file") == files_before + 2


def test_verify_only_looks_at_the_last_n_weekdays(rig: Rig):
    seeded(rig)

    verify(rig.archive, today=WED, days=2)

    assert sorted(rig.transport.calls) == sorted(urls(TUE) + urls(WED))  # MON is out of range

    rig.transport.calls.clear()
    verify(rig.archive, today=SUN, days=1)  # the last weekday before a Sunday is the Friday: nothing held there
    assert rig.transport.calls == []


def test_verify_skips_files_that_were_never_fetched(rig: Rig):
    rig.transport.serve_ok(TUE, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, TUE), not_found())
    backfill(rig.archive, TUE, TUE, today=TODAY)
    rig.transport.calls.clear()

    result = verify(rig.archive, today=TUE, days=1)

    assert sorted(rig.transport.calls) == sorted(urls(TUE, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE))
    assert result.checked == 3


def test_verify_reports_a_file_it_could_not_re_check_and_does_not_register_junk(rig: Rig):
    seeded(rig)
    rig.transport.serve(url_for(FileKind.CASH, FileFormat.NEW, WED), Response(200, b"<html>maintenance</html>"))
    rig.transport.serve(url_for(FileKind.FNO, FileFormat.NEW, WED), Response(503, b""))
    files_before = rig.events.count("nse_file")

    result = verify(rig.archive, today=WED, days=1)

    assert result.revisions == [] and result.checked == 2
    assert len(result.problems) == 2
    assert any("cash" in p and "HTML" in p for p in result.problems)
    assert rig.events.count("nse_file") == files_before
    assert rig.archive.day_status(WED, TODAY) is DayStatus.COMPLETE


def test_verify_keeps_a_revision_that_does_not_parse_but_leaves_the_manifest_row_for_a_retry(rig: Rig):
    seeded(rig)
    bad = payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED).replace(b"24010.6", b"abc")
    rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED), Response(200, bad))
    held = rig.store.get(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED).sha256

    result = verify(rig.archive, today=WED, days=1)

    assert [r.kind for r in result.revisions] == ["index_close"]
    assert len(result.problems) == 1 and "parsed" in result.problems[0]
    assert rig.events.count("nse_file") == 13  # the revised file is registered
    assert rig.events.count("index_close") == 3  # but no parsed item for it
    assert rig.store.get(FileKind.INDEX_CLOSE, FileFormat.PLAIN, WED).sha256 == held  # so the next verify retries
    assert rig.archive.day_status(WED, TODAY) is DayStatus.COMPLETE
    assert len(verify(rig.archive, today=WED, days=1).revisions) == 1


def test_verify_stops_on_refusal_and_returns_what_it_found_so_far(rig: Rig):
    seeded(rig)
    rig.transport.serve(
        url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, TUE),
        Response(200, revised_bytes(FileKind.INDEX_CLOSE, FileFormat.PLAIN, TUE)),
    )
    refused = url_for(FileKind.CASH, FileFormat.NEW, WED)
    rig.transport.serve(refused, Response(403, b""))

    result = verify(rig.archive, today=WED, days=2)

    assert result.stopped_by_refusal is True
    assert [(r.kind, r.day) for r in result.revisions] == [("index_close", TUE)]
    assert "2024-07-17" in result.message and refused in result.message
    assert rig.archive.day_status(WED, TODAY) is DayStatus.COMPLETE


# ---- status -----------------------------------------------------------------------------------------------------


def test_status_lists_partial_and_pending_gaps(rig: Rig):
    rig.transport.serve_ok(MON, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)  # partial (past the window)
    rig.transport.serve(url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON), not_found())
    rig.transport.serve_ok(TUE)  # complete
    for url in urls(WED):
        rig.transport.serve(url, not_found())  # pending, inside the window
    backfill(rig.archive, MON, WED, today=TODAY)
    rig.transport.calls.clear()

    report = status(rig.archive, SAT, WED, today=TODAY)

    assert isinstance(report, StatusReport)
    assert (report.start, report.end) == (SAT, WED)
    assert report.counts == {"complete": 1, "no_session": 0, "partial": 1, "failed": 0, "pending": 1}
    assert report.gaps == [
        (MON, "participant_oi=absent"),
        (WED, "cash=pending, fno=pending, participant_oi=pending, index_close=pending"),
    ]
    assert rig.transport.calls == []  # the manifest only


def test_status_lists_failed_days_as_gaps_with_the_failed_kinds(rig: Rig):
    serve_html(rig, MON)
    backfill(rig.archive, MON, MON, today=TODAY)

    report = status(rig.archive, MON, MON, today=TODAY)

    assert report.counts["failed"] == 1 and report.counts["no_session"] == 0
    assert report.gaps == [(MON, "cash=failed, fno=failed, participant_oi=failed, index_close=failed")]


def test_status_does_not_count_a_holiday_as_a_gap_and_ignores_days_after_today(rig: Rig):
    serve_missing(rig, MON)
    backfill(rig.archive, MON, MON, today=TODAY)
    nothing_yet = "cash=pending, fno=pending, participant_oi=pending, index_close=pending"

    report = status(rig.archive, MON, date(2024, 7, 26), today=TODAY)  # the end is in the future

    assert report.end == date(2024, 7, 26)
    assert report.counts == {"complete": 0, "no_session": 1, "partial": 0, "failed": 0, "pending": 3}
    assert report.gaps == [(TUE, nothing_yet), (WED, nothing_yet), (TODAY, nothing_yet)]  # nothing after today


# ---- dates after today are never requested ----------------------------------------------------------------------


def test_backfill_never_requests_a_date_after_today_nor_today_before_its_close(rig: Rig):
    for day in (MON, TUE, WED):
        rig.transport.serve_ok(day)
    for url in urls(TODAY):  # today's files are not published yet: 404 inside the grace window
        rig.transport.serve(url, not_found())

    summary = backfill(rig.archive, MON, date(2024, 8, 18), today=TODAY)  # the end is a month in the future

    # the clock reads 07:30 IST today: today's close is still ahead, so today is not asked
    assert sorted(rig.transport.calls) == sorted(urls(MON) + urls(TUE) + urls(WED))
    assert rig.store.rows(date(2024, 7, 18), date(2024, 12, 31)) == []  # no manifest rows for today or later
    assert summary.days_processed == 4 and summary.complete == 3 and summary.pending == 1
    assert rig.archive.day_status(TODAY, TODAY) is DayStatus.PENDING

    rig.clock.set(ist(2024, 7, 18, 20, 0))  # the evening: today is asked, and only today
    rig.transport.calls.clear()
    backfill(rig.archive, MON, date(2024, 8, 18), today=TODAY)
    assert sorted(rig.transport.calls) == sorted(urls(TODAY))


def test_backfill_with_start_after_today_makes_no_requests(rig: Rig):
    summary = backfill(rig.archive, date(2024, 7, 22), date(2024, 7, 26), today=TODAY)

    assert rig.transport.calls == []
    assert summary.days_processed == 0 and not summary.stopped_by_refusal
    assert rig.store.rows(date(2024, 7, 1), date(2024, 12, 31)) == []


def test_backfill_with_start_after_end_makes_no_requests(rig: Rig):
    summary = backfill(rig.archive, WED, MON, today=TODAY)

    assert rig.transport.calls == []
    assert summary.days_processed == 0
    assert rig.store.rows(date(2024, 7, 1), date(2024, 12, 31)) == []


def test_daily_never_requests_a_date_after_today(rig: Rig):
    rig.clock.set(ist(2024, 7, 16, 20, 0))
    rig.transport.serve_ok(TUE)  # only today's and earlier files are scripted; anything else fails the test

    summary = daily(rig.archive, today=TUE, lookback_days=0)

    assert sorted(rig.transport.calls) == sorted(urls(TUE))
    assert summary.complete == 1
    assert rig.store.rows(WED, date(2024, 12, 31)) == []


# ---- circuit breakers --------------------------------------------------------------------------------------------

JULY = [date(2024, 7, d) for d in (8, 9, 10, 11, 12)]  # a full week, past the grace window on TODAY


def serve_status(rig: Rig, day: date, status_code: int, *kinds: FileKind) -> None:
    for url in urls(day, *kinds):
        rig.transport.serve(url, Response(status_code, b""))


def unparseable_index(day: date) -> bytes:
    """Passes validation (the header is right) but does not parse (a value is not a number)."""
    return payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, day).replace(b"24010.6", b"abc")


def distinct_calls(rig: Rig) -> list[str]:
    return list(dict.fromkeys(rig.transport.calls))


def test_the_thresholds_are_the_agreed_numbers():
    assert (MAX_CONSECUTIVE_FAILURES, MAX_FORMAT_FAILURE_DAYS, DEFAULT_MAX_NO_SESSION_STREAK, MAX_ATTEMPTS) == (
        10, 5, 4, 5,
    )


def test_the_run_stops_after_ten_failed_files_in_a_row(rig: Rig):
    serve_html(rig, JULY[0])  # a payload failure counts like a transient one
    for day in JULY[1:]:
        serve_status(rig, day, 503)

    summary = backfill(rig.archive, JULY[0], JULY[-1], today=TODAY)

    assert summary.stopped_by_breaker and not summary.stopped_by_refusal
    assert str(MAX_CONSECUTIVE_FAILURES) in summary.message and len(summary.message.splitlines()) == 1
    assert distinct_calls(rig) == (urls(JULY[0]) + urls(JULY[1]) + urls(JULY[2]))[:MAX_CONSECUTIVE_FAILURES]
    assert rig.archive.day_status(JULY[1], TODAY) is DayStatus.PENDING  # transient: never no_session


def test_a_successful_file_in_between_resets_the_failure_count(rig: Rig):
    for day in JULY[:4]:
        serve_status(rig, day, 503)
    rig.transport.serve_ok(JULY[2], FileKind.FNO)  # the tenth file succeeds: 9 failures, 1 success, 6 failures

    summary = backfill(rig.archive, JULY[0], JULY[3], today=TODAY)

    assert not summary.stopped_by_breaker
    assert len(distinct_calls(rig)) == 16


def test_a_404_neither_counts_nor_resets_the_failure_count(rig: Rig):
    serve_status(rig, JULY[0], 503)  # 4 failures
    serve_missing(rig, JULY[1])  # a holiday: neutral
    serve_status(rig, JULY[2], 503)  # 8
    serve_status(rig, JULY[3], 503)  # the tenth failure is this day's second file
    rig.transport.serve_ok(JULY[4])

    summary = backfill(rig.archive, JULY[0], JULY[4], today=TODAY)

    assert summary.stopped_by_breaker
    assert distinct_calls(rig)[-1] == url_for(FileKind.FNO, FileFormat.NEW, JULY[3])
    assert not set(urls(JULY[4])) & set(rig.transport.calls)


def test_one_kind_failing_to_parse_on_five_days_in_a_row_stops_the_run(rig: Rig):
    days = JULY + [MON]
    for day in days:
        rig.transport.serve_ok(day)
        rig.transport.serve(url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, day), Response(200, unparseable_index(day)))

    summary = backfill(rig.archive, days[0], days[-1], today=TODAY)

    assert summary.stopped_by_breaker
    assert "index_close" in summary.message and str(MAX_FORMAT_FAILURE_DAYS) in summary.message
    assert not set(urls(MON)) & set(rig.transport.calls)  # stopped before the sixth day


def test_a_success_of_that_kind_resets_its_parse_failure_count(rig: Rig):
    days = JULY + [MON]
    for i, day in enumerate(days):
        rig.transport.serve_ok(day)
        if i != 2:  # 2 failures, a good file, 3 failures
            rig.transport.serve(
                url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, day), Response(200, unparseable_index(day))
            )

    summary = backfill(rig.archive, days[0], days[-1], today=TODAY)

    assert not summary.stopped_by_breaker
    assert summary.days_processed == 6


@pytest.mark.parametrize(
    "neutral",
    [FileOutcome.HELD, FileOutcome.REPARSED, FileOutcome.REPARSE_FAILED, FileOutcome.NOT_FOUND, FileOutcome.CAPPED,
     FileOutcome.BEFORE_CLOSE],
)
def test_an_outcome_with_no_successful_request_neither_counts_nor_resets(neutral):
    breaker = _Breaker()
    for _ in range(MAX_CONSECUTIVE_FAILURES - 1):
        breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, FileOutcome.TRANSIENT, "503")
    breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, neutral, "")

    with pytest.raises(_Tripped):
        breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, FileOutcome.TRANSIENT, "503")


@pytest.mark.parametrize("neutral", [FileOutcome.HELD, FileOutcome.REPARSED])
def test_a_held_or_re_parsed_file_does_not_reset_the_format_failure_count(neutral):
    breaker = _Breaker()
    for _ in range(MAX_FORMAT_FAILURE_DAYS - 1):
        breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, FileOutcome.PARSE_FAILED, "bad")
        breaker.record(MON, FileKind.CASH, FileFormat.NEW, FileOutcome.FETCHED, "")  # keeps the other count low
    breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, neutral, "")

    with pytest.raises(_Tripped, match="index_close"):
        breaker.record(MON, FileKind.INDEX_CLOSE, FileFormat.PLAIN, FileOutcome.PARSE_FAILED, "bad")


def test_a_rerun_over_partial_days_during_an_outage_still_stops(rig: Rig):
    days = JULY + [MON, TUE]
    for day in days:  # first run: the zips arrive, the small files fail; a fetched file resets the count each day
        rig.transport.serve_ok(day, FileKind.CASH, FileKind.FNO)
        serve_status(rig, day, 503, *SMALL_KINDS)
    assert not backfill(rig.archive, days[0], days[-1], today=TODAY).stopped_by_breaker
    rig.transport.calls.clear()

    # the rerun: the zips are held (no request), only the small files are asked and keep failing
    summary = backfill(rig.archive, days[0], days[-1], today=TODAY)

    assert summary.stopped_by_breaker
    assert len(distinct_calls(rig)) == MAX_CONSECUTIVE_FAILURES  # 2 per day: stopped after five days
    assert not set(urls(days[5])) & set(rig.transport.calls)


def test_identical_bytes_in_verify_are_a_successful_request_and_reset_the_count(tmp_path: Path):
    rig = Rig(tmp_path, ist(2024, 7, 18, 7, 30))
    for day in JULY:
        rig.transport.serve_ok(day)
    backfill(rig.archive, JULY[0], JULY[-1], today=TODAY)
    for day in JULY:  # three of every day's four re-checks fail; index close comes back identical
        serve_status(rig, day, 503, FileKind.CASH, FileKind.FNO, FileKind.PARTICIPANT_OI)

    result = verify(rig.archive, today=JULY[-1], days=5)

    assert not result.stopped_by_breaker  # 15 failures, never more than 3 in a row
    assert result.checked == 5


def test_daily_has_the_same_breaker(rig: Rig):
    for day in JULY + [MON, TUE, WED]:
        serve_status(rig, day, 503)

    summary = daily(rig.archive, today=WED, lookback_days=10)

    assert summary.stopped_by_breaker
    assert len(distinct_calls(rig)) == MAX_CONSECUTIVE_FAILURES


def test_verify_stops_after_ten_failed_re_checks_in_a_row(rig: Rig):
    seeded(rig)
    for day in (MON, TUE, WED):
        serve_status(rig, day, 503)

    result = verify(rig.archive, today=WED, days=3)

    assert result.stopped_by_breaker and not result.stopped_by_refusal
    assert len(distinct_calls(rig)) == MAX_CONSECUTIVE_FAILURES
    assert str(MAX_CONSECUTIVE_FAILURES) in result.message


# ---- a blanket 404 must not turn history into holidays -----------------------------------------------------------


def test_more_than_four_new_no_session_days_in_a_row_stop_the_run_and_stay_unsettled(rig: Rig):
    for day in JULY:
        serve_missing(rig, day)
    rig.transport.serve_ok(MON)

    summary = backfill(rig.archive, JULY[0], MON, today=TODAY)

    assert summary.stopped_by_breaker
    assert "no_session" in summary.message and len(summary.message.splitlines()) == 1
    assert summary.no_session == 0 and summary.pending == 5
    assert not set(urls(MON)) & set(rig.transport.calls)
    for day in JULY:
        assert rig.archive.day_status(day, TODAY) is DayStatus.PENDING  # not settled as holidays
    report = status(rig.archive, JULY[0], JULY[-1], today=TODAY)
    assert report.counts["no_session"] == 0 and [day for day, _ in report.gaps] == JULY

    rig.transport.calls.clear()
    backfill(rig.archive, JULY[0], JULY[-1], today=TODAY)  # the next ordinary run asks them again
    assert sorted(distinct_calls(rig)) == sorted(url for day in JULY for url in urls(day))


def test_a_longer_no_session_streak_is_accepted_when_allowed(rig: Rig):
    for day in JULY:
        serve_missing(rig, day)

    summary = backfill(rig.archive, JULY[0], JULY[-1], today=TODAY, max_no_session_streak=5)

    assert not summary.stopped_by_breaker and summary.no_session == 5
    assert all(rig.archive.day_status(day, TODAY) is DayStatus.NO_SESSION for day in JULY)


def test_a_day_with_a_held_file_resets_the_no_session_streak(rig: Rig):
    rig.transport.serve_ok(JULY[3])
    backfill(rig.archive, JULY[3], JULY[3], today=TODAY)  # already complete: skipped below, but it is held
    serve_missing(rig, JULY[0])
    rig.transport.serve_ok(JULY[1])  # processed in the run and held
    serve_missing(rig, JULY[2])
    serve_missing(rig, JULY[4])

    summary = backfill(rig.archive, JULY[0], JULY[4], today=TODAY, max_no_session_streak=1)

    assert not summary.stopped_by_breaker and summary.no_session == 3


def test_recheck_no_session_asks_settled_holidays_again(rig: Rig):
    serve_missing(rig, MON)
    backfill(rig.archive, MON, MON, today=TODAY)
    assert rig.archive.day_status(MON, TODAY) is DayStatus.NO_SESSION
    rig.transport.serve_ok(MON)  # it was a trading day after all
    rig.transport.calls.clear()

    assert backfill(rig.archive, MON, MON, today=TODAY).days_processed == 0
    assert rig.transport.calls == []

    summary = backfill(rig.archive, MON, MON, today=TODAY, recheck_no_session=True)

    assert sorted(rig.transport.calls) == sorted(urls(MON))
    assert summary.complete == 1


# ---- the attempts cap in a run, and in status --------------------------------------------------------------------


def test_capped_rows_are_skipped_unless_retry_failed_and_still_show_in_status(rig: Rig):
    oi = url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON)
    rig.transport.serve_ok(MON, FileKind.CASH, FileKind.FNO, FileKind.INDEX_CLOSE)
    rig.transport.serve(oi, Response(200, b"<html>maintenance</html>"))
    for _ in range(MAX_ATTEMPTS):
        backfill(rig.archive, MON, MON, today=TODAY)
    rig.transport.calls.clear()

    backfill(rig.archive, MON, MON, today=TODAY)
    daily(rig.archive, today=MON, lookback_days=0)

    assert oi not in rig.transport.calls
    report = status(rig.archive, MON, MON, today=TODAY)
    assert report.counts["partial"] == 1
    assert report.gaps == [(MON, f"participant_oi=failed (gave up after {MAX_ATTEMPTS} attempts; --retry-failed asks again)")]

    rig.transport.calls.clear()
    backfill(rig.archive, MON, MON, today=TODAY, retry_failed=True)
    assert rig.transport.calls == [oi]


# ---- weekend sessions --------------------------------------------------------------------------------------------


def test_backfill_status_and_verify_include_the_weekend_sessions(tmp_path: Path):
    fri, sat, mon = date(2024, 1, 19), date(2024, 1, 20), date(2024, 1, 22)  # 2024-01-20 is a listed session
    later = date(2024, 1, 25)
    rig = Rig(tmp_path, ist(2024, 1, 25, 9, 0))
    for day in (fri, sat, mon):
        rig.transport.serve_ok(day)

    summary = backfill(rig.archive, fri, mon, today=later)

    assert sorted(rig.transport.calls) == sorted(urls(fri) + urls(sat) + urls(mon))
    assert summary.complete == 3
    assert status(rig.archive, fri, mon, today=later).counts["complete"] == 3
    rig.transport.calls.clear()
    verify(rig.archive, today=mon, days=2)
    assert sorted(rig.transport.calls) == sorted(urls(sat) + urls(mon))


def test_daily_includes_a_weekend_session(tmp_path: Path):
    sat = date(2024, 1, 20)
    rig = Rig(tmp_path, ist(2024, 1, 20, 20, 0))
    rig.transport.serve_ok(sat)

    summary = daily(rig.archive, today=sat, lookback_days=0)

    assert sorted(rig.transport.calls) == sorted(urls(sat)) and summary.complete == 1


def test_a_listed_weekend_session_that_404s_next_to_a_holiday_does_not_trip_the_streak(tmp_path: Path):
    # Diwali 2019: the listed Sunday 2019-10-27 (muhurat) and the Monday holiday after it both 404 here
    rig = Rig(tmp_path, ist(2019, 11, 5, 9, 0))
    holidays = (date(2019, 10, 27), date(2019, 10, 28))
    for day in (date(2019, 10, d) for d in range(21, 32)):
        if day in holidays:
            serve_missing(rig, day)
        elif day.weekday() < 5:
            rig.transport.serve_ok(day)

    summary = backfill(rig.archive, date(2019, 10, 21), date(2019, 10, 31), today=date(2019, 11, 5))

    assert not summary.stopped_by_breaker
    assert summary.no_session == 2 and summary.complete == 8
