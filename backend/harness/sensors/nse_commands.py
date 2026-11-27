"""Commands over NseArchive: backfill a range, catch up daily, verify held files, report status.

``backfill`` and ``daily`` re-process a day while its status is PENDING, PARTIAL or FAILED and leave COMPLETE and
NO_SESSION days alone (a holiday costs several requests to re-ask, and a decided day does not change);
``recheck_no_session`` asks NO_SESSION days again. The days iterated are the weekdays plus the catalog's
EXTRA_SESSIONS. A refusal from the server (a ``RefusedError`` out of the fetcher) ends the run: the summary says so
and names the date and URL; the manifest already holds everything fetched before it, so the next run resumes where
this one stopped.

Circuit breakers (backfill, daily and verify) also end a run, with a one-line message:
- ``MAX_CONSECUTIVE_FAILURES`` failed files (transient, invalid, unparseable, unregistrable) with no successful
  request in between (a file fetched, or in verify a re-fetch that succeeded); a 404 neither counts nor resets, and
  neither does a file that needed no request (held, re-parsed from disk, capped, before the close);
- one (kind, format) failing validation or parsing on ``MAX_FORMAT_FAILURE_DAYS`` days in a row (a successful
  request of that kind and format resets it);
- a day that would be NO_SESSION making a run of more than ``max_no_session_streak`` contiguous NO_SESSION session
  days (backfill and daily). The run is counted in the manifest, across runs: days settled earlier count, as do this
  run's not-yet-settled ones and the listed weekend sessions; a day with nothing held that is still undecided is passed
  over, neither counted nor ending the run. Every settled day of that run is put back to pending, so a blanket 404
  never settles history as holidays: the next ordinary run asks them again, and stops again while the 404s go on.

A NO_SESSION day is only settled once the run vouches for it: when a later day in the same run has a held file, or
when the run ends normally. Until then its 404s past the grace window stay pending, so a run that ends early in any
way (a refusal, a breaker, Ctrl-C, an error, or a kill with no cleanup) leaves those days to be asked again. A day
whose big files fail for any reason but a 404 is not NO_SESSION at all: it stays pending until they answer.

``daily`` covers every session day from the earlier of ``today - lookback_days`` and the day after the last
COMPLETE day in the manifest, through today.

``verify`` re-fetches files that are already held and records changed bytes as revisions. ``status`` reads the
manifest only.

No wall-clock reads in the commands: "today" is a parameter, and fetch times come from ``archive.clock``. ``main``
is the command line: it builds the real transport, fetcher and stores, and reads the system clock once (a test
passes its own clock). Run it from ``backend/`` as ``python -m harness.sensors.nse_commands <command> ...``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

from sqlalchemy.exc import SQLAlchemyError

from harness.clock import Clock, system_clock
from harness.sensors.nse_archive import MAX_ATTEMPTS, DayReport, DayStatus, FileOutcome, NseArchive
from harness.sensors.nse_archive_store import ArchiveStore, DayState, PayloadError
from harness.sensors.nse_catalog import (
    IST,
    FileFormat,
    FileKind,
    event_time_for,
    filename_for,
    formats_for,
    is_session_candidate,
    session_days,
    url_for,
)
from harness.sensors.nse_fetch import Fetcher, Outcome, RefusedError, Response, Transport, UrllibTransport
from harness.sensors.nse_parse import ParseError, parse_index_close, parse_participant_oi, register_parsed
from harness.sensors.nse_register import RegistrationError, register_file
from harness.store import EventStore, make_session_factory

_DECIDED = (DayStatus.COMPLETE, DayStatus.NO_SESSION)  # a day in one of these is not asked about again

MAX_CONSECUTIVE_FAILURES = 10  # failed files in a row, with no fetched or held file in between, end the run
MAX_FORMAT_FAILURE_DAYS = 5  # one (kind, format) failing validation or parsing this many days in a row ends the run
DEFAULT_MAX_NO_SESSION_STREAK = 4  # more newly resolved no-session days in a row than this end the run

# Only a request that succeeded resets the breakers. A held or re-parsed file made no request, so it says nothing
# about whether the archive is up: counting it as a success would let a rerun over partial days hammer an archive
# that is down. In verify, a re-fetch that came back identical is a successful request and is reported as FETCHED.
_SUCCESSES = (FileOutcome.FETCHED,)
_FAILURES = (FileOutcome.TRANSIENT, FileOutcome.INVALID, FileOutcome.PARSE_FAILED, FileOutcome.UNREGISTRABLE)
_CONTENT_FAILURES = (FileOutcome.INVALID, FileOutcome.PARSE_FAILED)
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
    stopped_by_breaker: bool = False  # a circuit breaker ended the run (see the module docstring)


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
    stopped_by_breaker: bool = False


@dataclass(frozen=True)
class StatusReport:
    start: date
    end: date
    counts: dict[str, int]  # every DayStatus value -> number of session days
    gaps: list[tuple[date, str]]  # PARTIAL, FAILED and PENDING days with the kinds that are not fetched


# ---- backfill and daily ------------------------------------------------------------------------------------------


class _Tripped(Exception):
    """A circuit breaker opened: the message is the one line to print."""


class _Breaker:
    """Counts failed files across a run; raises _Tripped when a threshold is reached."""

    def __init__(self) -> None:
        self._failures = 0
        self._content_failures: dict[tuple[FileKind, FileFormat], int] = {}

    def record(self, day: date, kind: FileKind, fmt: FileFormat, outcome: FileOutcome, detail: str) -> None:
        key = (kind, fmt)
        if outcome in _SUCCESSES:
            self._failures = 0
            self._content_failures[key] = 0
            return
        if outcome not in _FAILURES:  # a 404, or no request at all (held, re-parsed, capped, before the close)
            return
        self._failures += 1
        label = f"{kind.value} ({fmt.value}) {day:%Y-%m-%d}"
        if outcome in _CONTENT_FAILURES:
            self._content_failures[key] = self._content_failures.get(key, 0) + 1
            if self._content_failures[key] >= MAX_FORMAT_FAILURE_DAYS:
                raise _Tripped(
                    f"stopped: {kind.value} ({fmt.value}) failed validation or parsing on {MAX_FORMAT_FAILURE_DAYS} "
                    f"days in a row (last {label}: {_one_line(detail, 100)}); the file layout may have changed, "
                    "fix the parser or check the files before rerunning"
                )
        if self._failures >= MAX_CONSECUTIVE_FAILURES:
            raise _Tripped(
                f"stopped: {MAX_CONSECUTIVE_FAILURES} files in a row failed with no success in between (last "
                f"{label}: {_one_line(detail, 100)}); the archive may be down or serving error pages, rerun later"
            )


def backfill(
    archive: NseArchive,
    start: date,
    end: date,
    *,
    today: date,
    progress: Callable[[DayReport], None] | None = None,
    retry_failed: bool = False,
    recheck_no_session: bool = False,
    max_no_session_streak: int = DEFAULT_MAX_NO_SESSION_STREAK,
) -> RunSummary:
    # a date after today cannot have files yet: asking would only record 404s that never settle
    return _run(
        archive,
        session_days(start, min(end, today)),
        today=today,
        progress=progress,
        retry_failed=retry_failed,
        recheck_no_session=recheck_no_session,
        max_no_session_streak=max_no_session_streak,
    )


def daily(
    archive: NseArchive,
    *,
    today: date,
    lookback_days: int = 7,
    progress: Callable[[DayReport], None] | None = None,
    retry_failed: bool = False,
    max_no_session_streak: int = DEFAULT_MAX_NO_SESSION_STREAK,
) -> RunSummary:
    """Catch up every undecided session day since the last complete day, and at least the last ``lookback_days``.

    The run starts at the earlier of ``today - lookback_days`` and the day after the last COMPLETE day in the
    manifest (the lookback alone when no day is complete yet), and ends at ``today``; a day whose close is still
    ahead of the clock is not requested.
    """
    start = today - timedelta(days=lookback_days)
    last_complete = _last_complete_day(archive, today)
    if last_complete is not None:
        start = min(start, last_complete + timedelta(days=1))
    return _run(
        archive,
        session_days(start, today),
        today=today,
        progress=progress,
        retry_failed=retry_failed,
        max_no_session_streak=max_no_session_streak,
    )


def _last_complete_day(archive: NseArchive, today: date) -> date | None:
    """The latest day up to ``today`` whose every kind is fetched, from the manifest; None if there is none."""
    fetched_days = sorted({r.day for r in archive.store.rows(date.min, today) if r.state is DayState.FETCHED},
                          reverse=True)
    for day in fetched_days:
        if archive.day_status(day, today) is DayStatus.COMPLETE:
            return day
    return None


def _run(
    archive: NseArchive,
    days,
    *,
    today: date,
    progress: Callable[[DayReport], None] | None,
    retry_failed: bool = False,
    recheck_no_session: bool = False,
    max_no_session_streak: int = DEFAULT_MAX_NO_SESSION_STREAK,
) -> RunSummary:
    """Fetch each undecided day; settle a no_session day only once the run vouches for it.

    Every day is fetched with ``defer_absent``: its past-window 404s stay PENDING until the run settles them. A day
    that would not be no_session is settled at once. A day that would be no_session is first checked against the
    run of contiguous no_session session days around it (settled ones from the manifest, and this run's unsettled
    ones); more than ``max_no_session_streak`` stops the run and reopens every settled day of that run. Otherwise the
    day waits, unsettled, until a day with a held file comes or the run ends normally, and only then is settled.
    So a run that ends early in any way (a refusal, a breaker, Ctrl-C, an error, a kill) leaves none of its trailing
    no_session days settled, and the manifest never holds a longer run of no_session days than the threshold allows
    when it was settled.
    """
    processed: list[date] = []
    breaker = _Breaker()
    waiting: list[date] = []  # judged no_session in this run, not settled yet

    def settle_waiting() -> None:
        for waiting_day in waiting:
            archive.settle_deferred(waiting_day)
        waiting.clear()

    def stop(refused: bool, message: str, *, tripped: bool = False) -> RunSummary:
        return _summary(archive, processed, today, refused, message, breaker=tripped)

    for day in days:
        before = archive.day_status(day, today)
        if before is DayStatus.COMPLETE:
            settle_waiting()  # a held day after them: they are not one long closure
            continue
        if before is DayStatus.NO_SESSION and not recheck_no_session:
            continue
        try:
            report = archive.fetch_day(
                day,
                # a re-checked holiday's absent rows are asked whatever their attempts
                retry_failed=retry_failed or before is DayStatus.NO_SESSION,
                on_file=lambda kind, fmt, outcome, detail, day=day: breaker.record(day, kind, fmt, outcome, detail),
                defer_absent=True,
            )
        except RefusedError as exc:
            return stop(True, f"stopped: the archive refused the request while fetching {day:%Y-%m-%d}: {exc}")
        except _Tripped as exc:
            return stop(False, str(exc), tripped=True)
        processed.append(day)
        if progress is not None:
            progress(report)
        would_be = archive.day_status(day, today, as_settled=True)
        if would_be is DayStatus.NO_SESSION:
            block = _no_session_block(archive, day, today, set(waiting))
            if len(block) > max_no_session_streak:
                detail = f"404 in a run of {len(block)} no_session days: not settled, asked again on the next run"
                for held_back in block:
                    archive.reopen(held_back, detail)  # the settled ones; this run's waiting days never were
                message = (
                    f"stopped: {len(block)} session days in a row ({block[0]:%Y-%m-%d} to {block[-1]:%Y-%m-%d}) "
                    f"are no_session, more than {max_no_session_streak}; a blanket 404 is likelier than a closure, so "
                    "none of them stays settled and the next run asks again (for a real long closure use "
                    "--max-no-session-streak)"
                )
                return stop(False, message, tripped=True)
            waiting.append(day)
            continue
        if would_be is not DayStatus.PENDING:  # an undecided day keeps its 404s pending: asked again, never capped
            archive.settle_deferred(day)
        if any(state is DayState.FETCHED for state in archive.kind_states(day).values()):
            settle_waiting()
    settle_waiting()
    return stop(False, f"processed {len(processed)} day(s)")


def _no_session_block(archive: NseArchive, day: date, today: date, waiting: set[date]) -> list[date]:
    """The run of no_session session days around ``day``: settled in the manifest, or waiting.

    The run ends at a day with a held file or with nothing recorded. A day that was asked but holds no file and is not
    no_session (transient or repeated failures) proves nothing either way: it is passed over without being counted.
    """

    def run_from(direction: int) -> list[date]:
        found: list[date] = []
        other = _step(day, direction)
        while other <= today:
            if other in waiting or archive.day_status(other, today) is DayStatus.NO_SESSION:
                found.append(other)
            elif not archive.store.rows(other, other) or DayState.FETCHED in archive.kind_states(other).values():
                break
            other = _step(other, direction)
        return found

    return run_from(-1)[::-1] + [day] + run_from(1)


def _step(day: date, direction: int) -> date:
    """The next session day before (-1) or after (1) ``day``."""
    other = day + timedelta(days=direction)
    while not is_session_candidate(other):
        other += timedelta(days=direction)
    return other


def _summary(
    archive: NseArchive, processed: list[date], today: date, refused: bool, message: str, *, breaker: bool = False
) -> RunSummary:
    """Counts of the processed days' statuses as the manifest holds them now (an unsettled day counts as pending)."""
    counts = {status: 0 for status in DayStatus}
    for day in processed:
        counts[archive.day_status(day, today)] += 1
    return RunSummary(
        days_processed=len(processed),
        complete=counts[DayStatus.COMPLETE],
        no_session=counts[DayStatus.NO_SESSION],
        partial=counts[DayStatus.PARTIAL],
        failed=counts[DayStatus.FAILED],
        pending=counts[DayStatus.PENDING],
        stopped_by_refusal=refused,
        message=message,
        stopped_by_breaker=breaker,
    )


# ---- verify ------------------------------------------------------------------------------------------------------


def verify(archive: NseArchive, *, today: date, days: int) -> VerifyResult:
    """Re-fetch the held files of the last ``days`` session days and record any whose bytes changed as revisions.

    Identical bytes change nothing. A changed file is saved as a revision, registered as observed at the moment it
    was seen and, for the two small kinds, re-parsed into a parsed item keyed by the new hash. The manifest row stays
    FETCHED and is pointed at the newest bytes, unless the new bytes could not be parsed: then the row is left alone
    so the next verify sees the same change again and retries. The circuit breakers apply (a 404 is neutral).
    """
    window = _last_session_days(today, days)
    breaker = _Breaker()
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
            outcome, detail = _verify_one(archive, row, url, result, label, revisions, problems)
            if outcome is not None:
                breaker.record(row.day, row.kind, row.fmt, outcome, detail)
        except RefusedError as exc:
            message = f"stopped: the archive refused the request while verifying {row.day:%Y-%m-%d}: {exc}"
            return VerifyResult(revisions, checked, problems, True, message)
        except _Tripped as exc:
            return VerifyResult(revisions, checked, problems, False, str(exc), stopped_by_breaker=True)
        if outcome in (FileOutcome.FETCHED, FileOutcome.PARSE_FAILED):
            checked += 1
    return VerifyResult(revisions, checked, problems, False, f"verified {checked} file(s), {len(revisions)} revision(s)")


def _verify_one(archive: NseArchive, row, url: str, result, label: str, revisions: list, problems: list):
    """Compare one re-fetched file with the held one; return its outcome for the breaker (None for a 404)."""
    if result.outcome is not Outcome.OK:
        problems.append(f"{label}: could not re-check ({result.outcome.value}, status {result.status})")
        if result.outcome is Outcome.NOT_FOUND:
            return None, ""
        return FileOutcome.TRANSIENT, f"{url}: {result.detail}"
    new_sha = hashlib.sha256(result.body).hexdigest()
    if new_sha == row.sha256:
        return FileOutcome.FETCHED, ""  # the re-fetch succeeded and matched: a successful request for the breaker
    try:
        revision, parse_problem = _record_revision(
            archive, row.kind, row.fmt, row.day, row.sha256 or "", url, result.body
        )
    except PayloadError as exc:
        problems.append(f"{label}: {exc}")
        return FileOutcome.INVALID, str(exc)
    except RegistrationError as exc:
        problems.append(f"{label}: {exc}")
        return FileOutcome.UNREGISTRABLE, str(exc)
    revisions.append(revision)
    if parse_problem is not None:
        problems.append(f"{label}: revision {new_sha[:8]} saved and registered but {parse_problem}")
        return FileOutcome.PARSE_FAILED, parse_problem
    return FileOutcome.FETCHED, ""


def _last_session_days(today: date, count: int) -> list[date]:
    """The last ``count`` weekdays or EXTRA_SESSIONS up to and including ``today``."""
    found: list[date] = []
    day = today
    while len(found) < count:
        if is_session_candidate(day):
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
    """Per-status day counts and the gaps, from the manifest only. Days after ``today`` are not counted.

    A kind whose every unfetched row is capped (no longer asked without ``--retry-failed``) says so in its gap.
    """
    counts = {s.value: 0 for s in DayStatus}
    gaps: list[tuple[date, str]] = []
    for day in session_days(start, min(end, today)):
        day_status = archive.day_status(day, today)
        counts[day_status.value] += 1
        if day_status in _DECIDED:
            continue
        rows = archive.store.rows(day, day)
        missing = []
        for kind, state in archive.kind_states(day).items():
            if state is DayState.FETCHED:
                continue
            text = f"{kind.value}={state.value}"
            unfetched = [r for r in rows if r.kind is kind and r.state is not DayState.FETCHED]
            known = {r.fmt for r in unfetched} == set(formats_for(kind, day))
            if unfetched and known and all(archive.is_capped(r, today) for r in unfetched):
                text += f" (gave up after {MAX_ATTEMPTS} attempts; --retry-failed asks again)"
            missing.append(text)
        gaps.append((day, ", ".join(missing)))
    return StatusReport(start, end, counts, gaps)


# ---- command line ------------------------------------------------------------------------------------------------

EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_INTERRUPTED = 0, 2, 3, 130

_TERMS_NOTE = (
    "refusing to make real requests: NSE's terms for automated downloads have not been reviewed and the address "
    "may be blocked; rerun with --accept-unreviewed-terms to go ahead on that basis"
)
_REAL_REQUEST_COMMANDS = ("backfill", "daily", "verify", "live-check")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def default_paths() -> tuple[Path, Path]:
    """The archive root and the event-store file, resolved from this package's location and never from the cwd."""
    backend = Path(__file__).resolve().parents[2]
    return backend / "data" / "nse_archive", backend / "data" / "harness_store.db"


class _UsageError(Exception):
    """Input the command cannot use (a bad path, an unreadable database): printed, then exit code 2."""


def _say(text: str) -> None:
    print(text.encode("ascii", "replace").decode("ascii"))


def _one_line(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _day_arg(text: str) -> date:
    if not _ISO_DATE.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a date, write it as YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a real calendar date") from None


def _day_or_today_arg(text: str) -> date | str:
    return "today" if text == "today" else _day_arg(text)


def _count_arg(minimum: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return value

    return parse


def _build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--root", type=Path, help="archive root (default: backend/data/nse_archive)")
    shared.add_argument("--db", type=Path, help="event-store file (default: backend/data/harness_store.db)")
    shared.add_argument(
        "--accept-unreviewed-terms",
        action="store_true",
        help="required by every command that makes a real request: NSE's terms for automated downloads are unreviewed",
    )
    parser = argparse.ArgumentParser(
        prog="python -m harness.sensors.nse_commands", description="Archive NSE's daily files."
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    retry = argparse.ArgumentParser(add_help=False)
    retry.add_argument(
        "--retry-failed",
        action="store_true",
        help=f"also ask failed or absent files that were given up on after {MAX_ATTEMPTS} attempts",
    )

    streak = argparse.ArgumentParser(add_help=False)
    streak.add_argument(
        "--max-no-session-streak",
        type=_count_arg(1),
        default=DEFAULT_MAX_NO_SESSION_STREAK,
        metavar="N",
        help="stop, and settle none of them, when more than N session days in a row would be no_session "
        f"(default {DEFAULT_MAX_NO_SESSION_STREAK}); raise it for a genuine long closure",
    )

    p = commands.add_parser(
        "backfill", parents=[shared, retry, streak], help="fetch every session day in a range not yet decided"
    )
    p.add_argument("--from", dest="start", type=_day_arg, required=True, metavar="YYYY-MM-DD")
    p.add_argument("--to", type=_day_or_today_arg, default="today", metavar="YYYY-MM-DD|today")
    p.add_argument(
        "--recheck-no-session", action="store_true", help="ask days already settled as no_session again"
    )

    p = commands.add_parser(
        "daily",
        parents=[shared, retry, streak],
        help="catch up the undecided session days since the last complete day (at least the last week)",
    )
    p.add_argument("--lookback-days", type=_count_arg(0), default=7, metavar="N")

    p = commands.add_parser("verify", parents=[shared], help="re-fetch held files and record changed bytes")
    p.add_argument("--days", type=_count_arg(1), required=True, metavar="N")

    p = commands.add_parser("status", parents=[shared], help="coverage and gaps from the manifest; no requests")
    p.add_argument("--from", dest="start", type=_day_arg, metavar="YYYY-MM-DD")
    p.add_argument("--to", type=_day_or_today_arg, default="today", metavar="YYYY-MM-DD|today")

    p = commands.add_parser(
        "live-check", parents=[shared], help="fetch one day into a temporary store and show what came back"
    )
    p.add_argument("--date", type=_day_arg, required=True, metavar="YYYY-MM-DD")
    return parser


class _NoRequests:
    """The transport behind ``status``: it reads the manifest only, so any request is a bug."""

    def get(self, url: str) -> Response:
        raise RuntimeError(f"status must not make requests (asked for {url})")


def _sqlite_url(path: Path) -> str:
    return "sqlite:///" + path.resolve().as_posix()


LOCK_NAME = "nse_archive.lock"


def _check_root(root: Path) -> None:
    if root.exists() and not root.is_dir():
        raise _UsageError(f"--root {root} exists and is not a directory")


@contextlib.contextmanager
def _run_lock(root: Path, clock: Clock):
    """Hold ``root/nse_archive.lock`` (created exclusively) for one run; another run holding it is a usage error.

    The lock is removed when the run ends, however it ends (Ctrl-C, a refusal, an error), and also when writing the
    lock's own line fails (the clock or the write raising). Only a lock this run created is ever removed: another
    run's lock makes ``os.open`` fail before anything is owned. Directories created only to hold the lock are removed
    again if they are still empty. A lock left by a killed run stays until deleted by hand.
    """
    _check_root(root)
    created: list[Path] = []
    missing = root
    while not missing.exists():
        created.append(missing)
        missing = missing.parent
    lock = root / LOCK_NAME
    owned = False
    try:
        root.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            owned = True
        except FileExistsError:
            try:
                recorded = _one_line(lock.read_text(encoding="ascii", errors="replace"), 80) or "no pid recorded"
            except OSError:
                recorded = "unreadable"
            raise _UsageError(
                f"another run holds the lock {lock} ({recorded}); delete that file only if no run is active"
            ) from None
        try:
            started = clock().isoformat(timespec="seconds")
            os.write(fd, f"pid {os.getpid()} started {started}\n".encode("ascii"))
        finally:
            os.close(fd)
        yield lock
    finally:
        if owned:
            try:
                lock.unlink()
            except OSError:
                pass
        for directory in created:  # deepest first
            try:
                directory.rmdir()
            except OSError:
                break


def _open(root: Path, db: Path, transport: Transport, clock: Clock, sleep: Callable[[float], None]):
    """Create the stores (and the database's directory) and return ``(archive, session_factory)``.

    Relative paths are resolved here, so every path stored in the manifest and the event store is absolute.
    """
    root, db = root.resolve(), db.resolve()
    _check_root(root)
    if db.is_dir():
        raise _UsageError(f"--db {db} is a directory, not a database file")
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        factory = make_session_factory(_sqlite_url(db))
        store = ArchiveStore(root, factory)
    except (OSError, SQLAlchemyError) as exc:
        raise _UsageError(f"cannot open the event store at {db}: {_one_line(str(exc))}") from None
    archive = NseArchive(
        fetcher=Fetcher(transport, sleep=sleep), archive=store, events=EventStore(factory), clock=clock
    )
    return archive, factory


def _dispose(factory) -> None:
    try:
        factory.kw["bind"].dispose()  # release the SQLite file (matters on Windows)
    except Exception:  # best effort: the process is about to end anyway
        pass


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    clock: Clock | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """Run one command. Tests inject ``transport``, ``clock`` and ``sleep``; a real run builds them here.

    Exit codes: 0 done, 2 usage, input or storage error (or another run holds the lock), 3 stopped by a refusal
    from the server or a circuit breaker, 130 interrupted.
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a usage error and 0 after --help
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    # First thing after parsing: no transport, directory or file exists before this passes.
    if args.command in _REAL_REQUEST_COMMANDS and not args.accept_unreviewed_terms:
        _say(_TERMS_NOTE)
        return EXIT_USAGE

    clock = clock or system_clock  # the one place the system clock is chosen
    today = clock().astimezone(IST).date()
    default_root, default_db = default_paths()
    root, db = (args.root or default_root).resolve(), (args.db or default_db).resolve()
    try:
        if args.command == "status":
            return _status_command(args, root, db, clock, today)
        if args.command == "live-check":
            if args.date > today:  # arguments first: a bad date never touches the lock
                raise _UsageError(
                    f"--date {args.date:%Y-%m-%d} is after today ({today:%Y-%m-%d}): nothing can be published yet"
                )
            # live-check writes only to a temporary store, but it makes requests: it locks the default root so it
            # never runs alongside a backfill against it
            with _run_lock(default_root.resolve(), clock):
                return _live_check_command(args, transport, clock, sleep, today)
        return _run_command(args, root, db, transport, clock, sleep, today)
    except _UsageError as exc:
        _say(f"error: {exc}")
        return EXIT_USAGE
    except (OSError, SQLAlchemyError) as exc:
        # storage failed mid-run (unwritable path, disk full, locked database): the manifest is consistent, so a
        # wrapper gets one line and the usual code 2, and a rerun resumes. RefusedError (3) is not an OSError.
        reason = getattr(exc, "orig", None) or exc
        detail = _one_line(f"{type(reason).__name__}: {reason}")
        _say(f"error: {detail}; everything fetched so far is recorded, rerun to resume")
        return EXIT_USAGE
    except KeyboardInterrupt:
        _say("interrupted: everything fetched so far is recorded, rerun the same command to resume")
        return EXIT_INTERRUPTED


def _run_command(args, root: Path, db: Path, transport, clock: Clock, sleep, today: date) -> int:
    if args.command == "backfill":
        end = today if args.to == "today" else args.to
        if args.start > end:
            raise _UsageError(f"--from {args.start:%Y-%m-%d} is after --to {end:%Y-%m-%d}")
    with _run_lock(root, clock):
        archive, factory = _open(root, db, transport or UrllibTransport(), clock, sleep or time.sleep)
        try:
            if args.command == "backfill":
                return _report_run(
                    backfill(
                        archive,
                        args.start,
                        end,
                        today=today,
                        progress=_print_day,
                        retry_failed=args.retry_failed,
                        recheck_no_session=args.recheck_no_session,
                        max_no_session_streak=args.max_no_session_streak,
                    )
                )
            if args.command == "daily":
                return _report_run(
                    daily(
                        archive,
                        today=today,
                        lookback_days=args.lookback_days,
                        progress=_print_day,
                        retry_failed=args.retry_failed,
                        max_no_session_streak=args.max_no_session_streak,
                    )
                )
            return _report_verify(verify(archive, today=today, days=args.days))
        finally:
            _dispose(factory)


def _print_day(report: DayReport) -> None:
    kinds = " ".join(f"{kind}={state}" for kind, state in report.kinds.items())
    _say(f"{report.day:%Y-%m-%d} {report.status.value} ({kinds})")


def _report_run(summary: RunSummary) -> int:
    stopped = summary.stopped_by_refusal or summary.stopped_by_breaker
    if stopped:
        _say(summary.message)
    _say(
        f"processed {summary.days_processed} day(s): complete={summary.complete} no_session={summary.no_session} "
        f"partial={summary.partial} failed={summary.failed} pending={summary.pending}"
    )
    return EXIT_REFUSED if stopped else EXIT_OK


def _report_verify(result: VerifyResult) -> int:
    for rev in result.revisions:
        _say(f"revision {rev.kind} ({rev.fmt}) {rev.day:%Y-%m-%d}: {rev.old_sha256[:8]} -> {rev.new_sha256[:8]}")
    for problem in result.problems:
        _say(f"problem: {problem}")
    _say(result.message)
    return EXIT_REFUSED if result.stopped_by_refusal or result.stopped_by_breaker else EXIT_OK


def _status_command(args, root: Path, db: Path, clock: Clock, today: date) -> int:
    end = today if args.to == "today" else args.to
    if args.start is not None and args.start > end:
        raise _UsageError(f"--from {args.start:%Y-%m-%d} is after --to {end:%Y-%m-%d}")
    if not db.is_file():  # status never creates the archive root or the database
        _say(f"no archive found: nothing has been fetched yet (no database at {db})")
        return EXIT_OK
    archive, factory = _open(root, db, _NoRequests(), clock, time.sleep)
    try:
        start = args.start
        if start is None:
            held = archive.store.rows(date.min, end)
            if not held:
                _say(f"no archive found: the database at {db} holds no fetched or attempted files yet")
                return EXIT_OK
            start = held[0].day
        report = status(archive, start, end, today=today)
    finally:
        _dispose(factory)
    counts = " ".join(f"{name}={number}" for name, number in report.counts.items())
    _say(f"{report.start:%Y-%m-%d} to {report.end:%Y-%m-%d}: {counts}")
    for day, missing in report.gaps:
        _say(f"gap {day:%Y-%m-%d}: {missing}")
    return EXIT_OK


def _live_check_command(args, transport, clock: Clock, sleep, today: date) -> int:
    day = args.date  # checked against today in main, before the lock
    transport = transport or UrllibTransport()
    with tempfile.TemporaryDirectory(prefix="nse_live_check_") as scratch:
        factory = make_session_factory()  # in memory: no event-store file to leave behind
        archive = NseArchive(
            fetcher=Fetcher(transport, sleep=sleep or time.sleep),
            archive=ArchiveStore(Path(scratch) / "archive", factory),
            events=EventStore(factory),
            clock=clock,
        )
        try:
            archive.fetch_day(day)
            for kind in FileKind:
                for fmt in formats_for(kind, day):
                    _say(_live_line(archive, kind, fmt, day))
        except RefusedError as exc:
            _say(f"stopped: the archive refused the request while fetching {day:%Y-%m-%d}: {exc}")
            return EXIT_REFUSED
        finally:
            _dispose(factory)
    return EXIT_OK


def _live_line(archive: NseArchive, kind: FileKind, fmt: FileFormat, day: date) -> str:
    row = archive.store.get(kind, fmt, day)
    head = f"{kind.value} ({fmt.value}) {day:%Y-%m-%d}"
    if row is None:
        return f"{head}: not requested, 0 bytes, sha256=-, state=none"
    if row.state is DayState.FETCHED:
        outcome, size, sha = "ok", Path(row.path).stat().st_size, (row.sha256 or "")[:8]
    else:
        if row.last_status == 404:
            outcome = "not_found"
        elif row.last_status == 200:
            outcome = f"unusable ({_one_line(row.last_detail)})"
        else:
            outcome = f"transient ({_one_line(row.last_detail)})"
        size, sha = 0, "-"
    return f"{head}: {outcome}, {size} bytes, sha256={sha}, state={row.state.value}"


if __name__ == "__main__":
    sys.exit(main())
