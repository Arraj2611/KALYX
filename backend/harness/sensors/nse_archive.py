"""NseArchive: fetch one trading day's files end to end and say honestly how complete the day is.

For each kind and format the catalog lists, ``fetch_day`` skips files already held, fetches the rest, validates and
saves the raw bytes, registers them in the event store, parses the two small kinds, and records the outcome in the
manifest. A 404 is only provisional: it stays PENDING while the date is inside the grace window (the archive can
publish late) and becomes ABSENT afterwards (with ``defer_absent`` it stays PENDING until ``settle_deferred``, so
the commands can decide whether a run of no-session days is believable before any of it is settled). A transient
failure is always PENDING, never evidence of a holiday.

A small file that was saved and registered but failed to parse keeps its sha256 and path on the FAILED row. While
those bytes are still on disk unchanged, later runs parse them again from disk and make no request; the parsed item
takes the stored ``nse_file`` item's times, so nothing becomes visible earlier than the file did. A FAILED row with no
such held file, or an ABSENT row, is not asked again once the day is past the grace window and the row has
``MAX_ATTEMPTS`` attempts, unless ``retry_failed`` is set; a PENDING row (transient, or inside the window) is never
capped. A day whose close (15:30 IST) is still ahead of the clock is not requested at all.

``fetch_day`` reports every file's ``FileOutcome`` to an optional observer, which the commands use for their circuit
breakers; an exception raised by the observer stops the day there (the manifest already holds that file's outcome).

``day_status`` reads the manifest only (no network). Decisions key on the row's ``DayState``, never on whether a
sha256 or path is stored: a FAILED or ABSENT row can still point at an older good file.

No wall-clock reads: "today" and ``fetched_at`` both come from the injected clock.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from harness.clock import Clock
from harness.sensors.nse_archive_store import ArchiveStore, DayState, ManifestRow, PayloadError
from harness.sensors.nse_catalog import (
    IST,
    SMALL_KINDS,
    FileFormat,
    FileKind,
    event_time_for,
    filename_for,
    formats_for,
    url_for,
)
from harness.sensors.nse_fetch import Fetcher, Outcome
from harness.sensors.nse_parse import ParseError, parse_index_close, parse_participant_oi, register_parsed
from harness.sensors.nse_register import ITEM_KIND, RegisteredFile, RegistrationError, register_file
from harness.store import EventStore

_PARSERS = {
    FileKind.PARTICIPANT_OI: parse_participant_oi,
    FileKind.INDEX_CLOSE: parse_index_close,
}

# A FAILED row without a held file, or an ABSENT row, past the grace window is not asked again after this many
# attempts (unless retry_failed). Each attempt is one manifest mark, so a 404 marked PENDING inside the window counts.
MAX_ATTEMPTS = 5
_FAR_FUTURE = datetime(9999, 12, 31, tzinfo=timezone.utc)


class DayStatus(str, Enum):
    COMPLETE = "complete"  # every kind has a fetched file
    # both small files absent past the grace window and no file pending for any reason but a 404: a holiday
    NO_SESSION = "no_session"
    PARTIAL = "partial"  # something fetched, something else absent or failed past the grace window
    FAILED = "failed"  # nothing fetched and a file keeps failing past the grace window: a gap, not a holiday
    PENDING = "pending"  # not decided yet: more fetching, or more time, is needed


class FileOutcome(str, Enum):
    """What happened to one (kind, format) file in ``fetch_day``."""

    FETCHED = "fetched"  # requested, validated, saved, registered (and parsed)
    HELD = "held"  # already fetched: no request
    REPARSED = "reparsed"  # a held file that had failed to parse now parsed from disk: no request
    REPARSE_FAILED = "reparse_failed"  # the held file still does not parse: no request
    NOT_FOUND = "not_found"  # HTTP 404
    TRANSIENT = "transient"  # 5xx, timeout, unexpected status after the fetcher's retries
    INVALID = "invalid"  # the body failed validation (HTML page, wrong header, wrong date, truncated)
    PARSE_FAILED = "parse_failed"  # saved and registered, but the parser rejected it
    UNREGISTRABLE = "unregistrable"  # the clock read before the day's close after the request: nothing saved
    CAPPED = "capped"  # not asked: attempts reached MAX_ATTEMPTS past the grace window
    BEFORE_CLOSE = "before_close"  # not asked: the day's close is still ahead of the clock


FileObserver = Callable[[FileKind, FileFormat, FileOutcome, str], None]


@dataclass(frozen=True)
class DayReport:
    day: date
    status: DayStatus
    kinds: dict[str, str]  # kind value -> fetched | held | pending | absent | failed
    outcomes: tuple[tuple[FileKind, FileFormat, FileOutcome], ...] = field(default=(), compare=False)


class NseArchive:
    def __init__(
        self,
        *,
        fetcher: Fetcher,
        archive: ArchiveStore,
        events: EventStore,
        clock: Clock,
        grace_days: int = 3,
    ) -> None:
        self._fetcher = fetcher
        self._store = archive
        self._events = events
        self._clock = clock
        self._grace_days = grace_days

    @property
    def fetcher(self) -> Fetcher:
        return self._fetcher

    @property
    def store(self) -> ArchiveStore:
        return self._store

    @property
    def events(self) -> EventStore:
        return self._events

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def grace_days(self) -> int:
        return self._grace_days

    # ---- fetching ----

    def fetch_day(
        self,
        day: date,
        *,
        retry_failed: bool = False,
        on_file: Optional[FileObserver] = None,
        defer_absent: bool = False,
    ) -> DayReport:
        """Fetch every file of ``day`` not already held. A RefusedError escapes; earlier files stay FETCHED.

        ``retry_failed`` asks capped rows again. ``on_file(kind, fmt, outcome, detail)`` is called after each file's
        outcome is recorded; whatever it raises propagates and ends the day there.

        With ``defer_absent`` a 404 past the grace window is recorded PENDING (status 404) instead of ABSENT, so the
        day cannot be settled (as NO_SESSION or anything else) until the caller calls ``settle_deferred``; whatever
        stops the caller first (an error, Ctrl-C, a kill) leaves the day asked again by the next run. The report
        then shows the status the day would have once settled.
        """
        fetched_now: set[FileKind] = set()
        outcomes: list[tuple[FileKind, FileFormat, FileOutcome]] = []
        before_close = self._clock() < event_time_for(day)
        for kind in FileKind:
            for fmt in formats_for(kind, day):
                row = self._store.get(kind, fmt, day)
                if row is not None and row.state is DayState.FETCHED:
                    outcome, detail = FileOutcome.HELD, ""
                elif before_close:
                    # nothing can be published before the close: do not ask, record nothing (the day stays pending)
                    outcome, detail = FileOutcome.BEFORE_CLOSE, f"the {day:%Y-%m-%d} close is still ahead"
                elif row is not None and self._reparsable(kind, row):
                    outcome, detail = self._reparse(kind, fmt, day, row, defer_absent)
                elif row is not None and not retry_failed and self.is_capped(row, self._today()):
                    outcome, detail = FileOutcome.CAPPED, f"gave up after {row.attempts} attempts"
                else:
                    outcome, detail = self._fetch_one(kind, fmt, day, defer_absent)
                if outcome in (FileOutcome.FETCHED, FileOutcome.REPARSED):
                    fetched_now.add(kind)
                outcomes.append((kind, fmt, outcome))
                if on_file is not None:
                    on_file(kind, fmt, outcome, detail)
        today = self._today()
        states = self._kind_states(day, settled_as_of=today if defer_absent else None)
        kinds = {
            kind.value: ("fetched" if kind in fetched_now else "held") if state is DayState.FETCHED else state.value
            for kind, state in states.items()
        }
        status = self.day_status(day, today, as_settled=defer_absent)
        return DayReport(day, status, kinds, tuple(outcomes))

    # ---- held files that failed to parse, and the attempts cap ----

    def held_file(self, row: ManifestRow) -> Optional[Path]:
        """The row's recorded file, if it is still on disk with exactly the recorded bytes; else None."""
        if not row.sha256 or not row.path:
            return None
        path = Path(row.path)
        try:
            with open(path, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except OSError:
            return None
        return path if digest == row.sha256 else None

    def is_capped(self, row: ManifestRow, today: date) -> bool:
        """True for a FAILED row without a held file, or an ABSENT row, past the window with MAX_ATTEMPTS attempts."""
        if row.state not in (DayState.FAILED, DayState.ABSENT):
            return False
        if (today - row.day).days < self._grace_days or row.attempts < MAX_ATTEMPTS:
            return False
        return row.state is DayState.ABSENT or self.held_file(row) is None

    def _reparsable(self, kind: FileKind, row: ManifestRow) -> bool:
        return kind in SMALL_KINDS and row.state is DayState.FAILED and self.held_file(row) is not None

    def _reparse(
        self, kind: FileKind, fmt: FileFormat, day: date, row: ManifestRow, defer_absent: bool = False
    ) -> tuple[FileOutcome, str]:
        """Parse the held bytes again, with no request. Falls back to fetching if the file item is not stored."""
        path = self.held_file(row)
        key = f"{kind.value}|{fmt.value}|{day:%Y-%m-%d}|{row.sha256[:16]}"
        stored = self._events.latest(ITEM_KIND, _FAR_FUTURE, key_prefix=key) if path is not None else None
        if path is None or stored is None:
            return self._fetch_one(kind, fmt, day, defer_absent)
        # point in time: the parsed item takes the stored file item's times, never anything computed now
        registered = RegisteredFile(
            key=stored.key,
            available_time=stored.available_time,
            availability=stored.payload.get("availability", ""),
            added=False,
        )
        try:
            parsed = _PARSERS[kind](path.read_bytes(), filename=filename_for(kind, fmt, day))
            register_parsed(self._events, registered, kind, parsed, day=day)
        except ParseError as exc:
            self._store.mark(kind, fmt, day, DayState.FAILED, status=row.last_status, detail=str(exc))
            return FileOutcome.REPARSE_FAILED, str(exc)
        self._store.mark(
            kind, fmt, day, DayState.FETCHED, status=row.last_status, detail="re-parsed from the held file",
            sha256=row.sha256, path=row.path,
        )
        return FileOutcome.REPARSED, ""

    def reopen(self, day: date, detail: str) -> None:
        """Put every ABSENT row of ``day`` back to PENDING (no attempt counted), so the next run asks again."""
        for row in self._store.rows(day, day):
            if row.state is DayState.ABSENT:
                self._store.reopen(row.kind, row.fmt, day, detail=detail)

    def settle_deferred(self, day: date) -> None:
        """Record as ABSENT (no attempt counted) the 404s past the grace window that ``defer_absent`` held back."""
        for row in self._store.rows(day, day):
            if self._is_deferred(row, self._today()):
                self._store.settle(row.kind, row.fmt, day, detail="not found")

    def _is_deferred(self, row: ManifestRow, today: date) -> bool:
        """A 404 past the grace window still recorded PENDING: held back, or taken back by ``reopen``."""
        past_window = (today - row.day).days >= self._grace_days
        return row.state is DayState.PENDING and row.last_status == 404 and past_window

    def _fetch_one(
        self, kind: FileKind, fmt: FileFormat, day: date, defer_absent: bool = False
    ) -> tuple[FileOutcome, str]:
        """Fetch, store, register and (small kinds) parse one file; return its outcome and a detail."""
        url = url_for(kind, fmt, day)
        result = self._fetcher.fetch(url)  # RefusedError propagates unchanged
        if result.outcome is Outcome.NOT_FOUND:
            inside_window = (self._today() - day).days < self._grace_days
            if inside_window:
                state, detail = DayState.PENDING, "not found"
            elif defer_absent:
                state, detail = DayState.PENDING, "not found; held back until the run settles the day"
            else:
                state, detail = DayState.ABSENT, "not found"
            self._store.mark(kind, fmt, day, state, status=result.status, detail=detail)
            return FileOutcome.NOT_FOUND, f"{url}: not found"
        if result.outcome is not Outcome.OK:
            self._store.mark(kind, fmt, day, DayState.PENDING, status=result.status, detail=result.detail)
            return FileOutcome.TRANSIENT, f"{url}: {result.detail}"

        fetched_at = self._clock()  # read after the fetch: the file did not exist for us before this moment
        close = event_time_for(day)
        if fetched_at < close:
            # Refuse before anything is written: a pre-close body saved to the canonical path would turn the real
            # file, fetched after the close, into a revision with the wrong availability.
            detail = (
                f"{kind.value} ({fmt.value}) for {day:%Y-%m-%d}: fetched_at {fetched_at.isoformat()} is earlier "
                f"than the trading day's close {close.isoformat()}; not saved, registered or parsed"
            )
            self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=detail)
            return FileOutcome.UNREGISTRABLE, detail
        try:
            saved = self._store.save_file(kind, fmt, day, result.body)
        except PayloadError as exc:
            self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc))
            return FileOutcome.INVALID, f"{url}: {exc}"
        try:
            registered = register_file(
                self._events, saved, kind=kind, fmt=fmt, day=day, url=url, fetched_at=fetched_at
            )
        except RegistrationError as exc:  # defence in depth: the pre-close check above should already have fired
            self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc))
            return FileOutcome.UNREGISTRABLE, str(exc)
        if kind in SMALL_KINDS:
            try:
                parsed = _PARSERS[kind](result.body, filename=filename_for(kind, fmt, day))
                register_parsed(self._events, registered, kind, parsed, day=day)
            except ParseError as exc:
                # the raw file and its nse_file item stay; only the parsed item is withheld. The row keeps the file's
                # hash and path so a later run parses those bytes again from disk instead of downloading them.
                self._store.mark(
                    kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc),
                    sha256=saved.sha256, path=str(saved.path),
                )
                return FileOutcome.PARSE_FAILED, str(exc)
        self._store.mark(
            kind,
            fmt,
            day,
            DayState.FETCHED,
            status=result.status,
            sha256=saved.sha256,
            path=str(saved.path),
        )
        return FileOutcome.FETCHED, ""

    # ---- status, from the manifest only ----

    def day_status(self, day: date, today: date, *, as_settled: bool = False) -> DayStatus:
        """The day's status from the manifest. ``as_settled`` reads held-back 404s as ABSENT: the status the day
        would have if ``settle_deferred`` were called now."""
        states = self._kind_states(day, settled_as_of=today if as_settled else None)
        past_window = (today - day).days >= self._grace_days
        fetched = {k for k, s in states.items() if s is DayState.FETCHED}
        # a failure or an absence only counts once the grace window has passed; before that it may still resolve
        settled_bad = {k for k, s in states.items() if s in (DayState.ABSENT, DayState.FAILED)} if past_window else set()

        if len(fetched) == len(states):
            return DayStatus.COMPLETE
        if fetched and settled_bad:
            return DayStatus.PARTIAL
        if not fetched and past_window:
            if any(s is DayState.FAILED for s in states.values()):
                return DayStatus.FAILED
            if all(states[k] is DayState.ABSENT for k in SMALL_KINDS) and not self._has_transient(day):
                return DayStatus.NO_SESSION
        return DayStatus.PENDING

    def _has_transient(self, day: date) -> bool:
        """True if any file of ``day`` is PENDING for a reason other than a 404: not proof that nothing was published."""
        return any(r.state is DayState.PENDING and r.last_status != 404 for r in self._store.rows(day, day))

    def kind_states(self, day: date) -> dict[FileKind, DayState]:
        """One folded state per kind from the manifest (no network); the public face of ``_kind_states``."""
        return self._kind_states(day)

    def _kind_states(self, day: date, settled_as_of: Optional[date] = None) -> dict[FileKind, DayState]:
        """One state per kind, folded across its formats (overlap days publish two).

        FETCHED if any format is; ABSENT only if every format is; FAILED if any is (and none FETCHED); else PENDING.
        With ``settled_as_of`` (a "today"), a held-back 404 past the grace window counts as ABSENT.
        """
        rows: dict[tuple[FileKind, FileFormat], ManifestRow] = {(r.kind, r.fmt): r for r in self._store.rows(day, day)}

        def state_of(row: ManifestRow) -> DayState:
            if settled_as_of is not None and self._is_deferred(row, settled_as_of):
                return DayState.ABSENT
            return row.state

        states: dict[FileKind, DayState] = {}
        for kind in FileKind:
            formats = [state_of(rows[(kind, fmt)]) if (kind, fmt) in rows else None for fmt in formats_for(kind, day)]
            if DayState.FETCHED in formats:
                states[kind] = DayState.FETCHED
            elif all(s is DayState.ABSENT for s in formats):
                states[kind] = DayState.ABSENT
            elif DayState.FAILED in formats:
                states[kind] = DayState.FAILED
            else:
                states[kind] = DayState.PENDING
        return states

    def _today(self) -> date:
        return self._clock().astimezone(IST).date()
