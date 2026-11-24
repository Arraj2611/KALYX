"""Commands over NseArchive: backfill a range, catch up daily, verify held files, report status.

``backfill`` and ``daily`` re-process a day while its status is PENDING, PARTIAL or FAILED and leave COMPLETE and
NO_SESSION days alone (a holiday costs several requests to re-ask, and a decided day does not change). A refusal
from the server (a ``RefusedError`` out of the fetcher) ends the run: the summary says so and names the date and
URL; the manifest already holds everything fetched before it, so the next run resumes where this one stopped.

``verify`` re-fetches files that are already held and records changed bytes as revisions. ``status`` reads the
manifest only.

No wall-clock reads: "today" is a parameter, and fetch times come from ``archive.clock``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

from harness.sensors.nse_archive import DayReport, DayStatus, NseArchive
from harness.sensors.nse_archive_store import DayState, PayloadError
from harness.sensors.nse_catalog import (
    FileFormat,
    FileKind,
    event_time_for,
    filename_for,
    url_for,
    weekdays,
)
from harness.sensors.nse_fetch import Outcome, RefusedError
from harness.sensors.nse_parse import ParseError, parse_index_close, parse_participant_oi, register_parsed
from harness.sensors.nse_register import RegistrationError, register_file

_DECIDED = (DayStatus.COMPLETE, DayStatus.NO_SESSION)  # a day in one of these is not asked about again
_PARSERS = {
    FileKind.PARTICIPANT_OI: parse_participant_oi,
    FileKind.INDEX_CLOSE: parse_index_close,
}


@dataclass(frozen=True)
class RunSummary:
    """What a backfill or daily run did. The status counts cover the days processed in this run."""

    days_processed: int
    complete: int
    no_session: int
    partial: int
    failed: int
    pending: int
    stopped_by_refusal: bool
    message: str


@dataclass(frozen=True)
class Revision:
    kind: str
    fmt: str
    day: date
    old_sha256: str
    new_sha256: str


@dataclass(frozen=True)
class VerifyResult:
    revisions: list[Revision]
    checked: int  # files re-fetched and compared
    problems: list[str]  # files that could not be compared, or whose revision could not be fully processed
    stopped_by_refusal: bool
    message: str


@dataclass(frozen=True)
class StatusReport:
    start: date
    end: date
    counts: dict[str, int]  # every DayStatus value -> number of weekdays
    gaps: list[tuple[date, str]]  # PARTIAL, FAILED and PENDING days with the kinds that are not fetched


# ---- backfill and daily ------------------------------------------------------------------------------------------


def backfill(
    archive: NseArchive,
    start: date,
    end: date,
    *,
    today: date,
    progress: Callable[[DayReport], None] | None = None,
) -> RunSummary:
    # a date after today cannot have files yet: asking would only record 404s that never settle
    return _run(archive, weekdays(start, min(end, today)), today=today, progress=progress)


def daily(archive: NseArchive, *, today: date, lookback_days: int = 7) -> RunSummary:
    """Catch up every undecided weekday from ``today - lookback_days`` through ``today``."""
    return _run(archive, weekdays(today - timedelta(days=lookback_days), today), today=today, progress=None)


def _run(archive: NseArchive, days, *, today: date, progress: Callable[[DayReport], None] | None) -> RunSummary:
    counts = {status: 0 for status in DayStatus}
    processed = 0
    for day in days:
        if archive.day_status(day, today) in _DECIDED:
            continue
        try:
            report = archive.fetch_day(day)
        except RefusedError as exc:
            message = f"stopped: the archive refused the request while fetching {day:%Y-%m-%d}: {exc}"
            return _summary(processed, counts, True, message)
        processed += 1
        counts[archive.day_status(day, today)] += 1
        if progress is not None:
            progress(report)
    return _summary(processed, counts, False, f"processed {processed} day(s)")


def _summary(processed: int, counts: dict[DayStatus, int], refused: bool, message: str) -> RunSummary:
    return RunSummary(
        days_processed=processed,
        complete=counts[DayStatus.COMPLETE],
        no_session=counts[DayStatus.NO_SESSION],
        partial=counts[DayStatus.PARTIAL],
        failed=counts[DayStatus.FAILED],
        pending=counts[DayStatus.PENDING],
        stopped_by_refusal=refused,
        message=message,
    )


# ---- verify ------------------------------------------------------------------------------------------------------


def verify(archive: NseArchive, *, today: date, days: int) -> VerifyResult:
    """Re-fetch the held files of the last ``days`` weekdays and record any whose bytes changed as revisions.

    Identical bytes change nothing. A changed file is saved as a revision, registered as observed at the moment it
    was seen and, for the two small kinds, re-parsed into a parsed item keyed by the new hash. The manifest row stays
    FETCHED and is pointed at the newest bytes, unless the new bytes could not be parsed: then the row is left alone
    so the next verify sees the same change again and retries.
    """
    window = _last_weekdays(today, days)
    revisions: list[Revision] = []
    problems: list[str] = []
    checked = 0
    if not window:
        return VerifyResult(revisions, checked, problems, False, "nothing to verify")
    held = [r for r in archive.store.rows(min(window), max(window)) if r.state is DayState.FETCHED]
    for row in held:
        label = f"{row.kind.value} ({row.fmt.value}) for {row.day:%Y-%m-%d}"
        url = url_for(row.kind, row.fmt, row.day)
        try:
            result = archive.fetcher.fetch(url)
        except RefusedError as exc:
            message = f"stopped: the archive refused the request while verifying {row.day:%Y-%m-%d}: {exc}"
            return VerifyResult(revisions, checked, problems, True, message)
        if result.outcome is not Outcome.OK:
            problems.append(f"{label}: could not re-check ({result.outcome.value}, status {result.status})")
            continue
        new_sha = hashlib.sha256(result.body).hexdigest()
        if new_sha == row.sha256:
            checked += 1
            continue
        try:
            revision = _record_revision(archive, row.kind, row.fmt, row.day, row.sha256 or "", url, result.body)
        except (PayloadError, RegistrationError) as exc:
            problems.append(f"{label}: {exc}")
            continue
        checked += 1
        revisions.append(revision[0])
        if revision[1] is not None:
            problems.append(f"{label}: revision {new_sha[:8]} saved and registered but {revision[1]}")
    return VerifyResult(revisions, checked, problems, False, f"verified {checked} file(s), {len(revisions)} revision(s)")


def _last_weekdays(today: date, count: int) -> list[date]:
    found: list[date] = []
    day = today
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day)
        day -= timedelta(days=1)
    return found


def _record_revision(
    archive: NseArchive,
    kind: FileKind,
    fmt: FileFormat,
    day: date,
    old_sha: str,
    url: str,
    body: bytes,
) -> tuple[Revision, str | None]:
    """Save, register and (small kinds) parse changed bytes. Returns the revision and a parse problem, if any.

    A PayloadError (invalid body) or RegistrationError (seen before the day's close) is raised before anything is
    written, so the held file and the manifest are untouched.
    """
    fetched_at = archive.clock()  # read after the fetch: the revision did not exist for us before this moment
    close = event_time_for(day)
    if fetched_at < close:
        raise RegistrationError(
            f"fetched_at {fetched_at.isoformat()} is earlier than the trading day's close {close.isoformat()}"
        )
    saved = archive.store.save_file(kind, fmt, day, body)
    registered = register_file(archive.events, saved, kind=kind, fmt=fmt, day=day, url=url, fetched_at=fetched_at)
    revision = Revision(kind.value, fmt.value, day, old_sha, saved.sha256)
    if kind in _PARSERS:
        try:
            parsed = _PARSERS[kind](body, filename=filename_for(kind, fmt, day))
            register_parsed(archive.events, registered, kind, parsed, day=day)
        except ParseError as exc:
            return revision, f"its content could not be parsed ({exc})"
    archive.store.mark(kind, fmt, day, DayState.FETCHED, status=200, detail=f"revision {saved.sha256[:8]}",
                       sha256=saved.sha256, path=str(saved.path))
    return revision, None


# ---- status ------------------------------------------------------------------------------------------------------


def status(archive: NseArchive, start: date, end: date, *, today: date) -> StatusReport:
    """Per-status day counts and the gaps, from the manifest only. Days after ``today`` are not counted."""
    counts = {s.value: 0 for s in DayStatus}
    gaps: list[tuple[date, str]] = []
    for day in weekdays(start, min(end, today)):
        day_status = archive.day_status(day, today)
        counts[day_status.value] += 1
        if day_status in _DECIDED:
            continue
        missing = [
            f"{kind.value}={state.value}" for kind, state in archive.kind_states(day).items() if state is not DayState.FETCHED
        ]
        gaps.append((day, ", ".join(missing)))
    return StatusReport(start, end, counts, gaps)
