"""NseArchive: fetch one trading day's files end to end and say honestly how complete the day is.

For each kind and format the catalog lists, ``fetch_day`` skips files already held, fetches the rest, validates and
saves the raw bytes, registers them in the event store, parses the two small kinds, and records the outcome in the
manifest. A 404 is only provisional: it stays PENDING while the date is inside the grace window (the archive can
publish late) and becomes ABSENT afterwards. A transient failure is always PENDING, never evidence of a holiday.

``day_status`` reads the manifest only (no network). Decisions key on the row's ``DayState``, never on whether a
sha256 or path is stored: a FAILED or ABSENT row can still point at an older good file.

No wall-clock reads: "today" and ``fetched_at`` both come from the injected clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum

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
from harness.sensors.nse_register import RegistrationError, register_file
from harness.store import EventStore

_PARSERS = {
    FileKind.PARTICIPANT_OI: parse_participant_oi,
    FileKind.INDEX_CLOSE: parse_index_close,
}


class DayStatus(str, Enum):
    COMPLETE = "complete"  # every kind has a fetched file
    NO_SESSION = "no_session"  # both small files absent past the grace window: a holiday, nothing was published
    PARTIAL = "partial"  # something fetched, something else absent or failed past the grace window
    FAILED = "failed"  # nothing fetched and a file keeps failing past the grace window: a gap, not a holiday
    PENDING = "pending"  # not decided yet: more fetching, or more time, is needed


@dataclass(frozen=True)
class DayReport:
    day: date
    status: DayStatus
    kinds: dict[str, str]  # kind value -> fetched | held | pending | absent | failed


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

    def fetch_day(self, day: date) -> DayReport:
        """Fetch every file of ``day`` not already held. A RefusedError escapes; earlier files stay FETCHED."""
        fetched_now: set[FileKind] = set()
        for kind in FileKind:
            for fmt in formats_for(kind, day):
                row = self._store.get(kind, fmt, day)
                if row is not None and row.state is DayState.FETCHED:
                    continue
                if self._fetch_one(kind, fmt, day):
                    fetched_now.add(kind)
        states = self._kind_states(day)
        kinds = {
            kind.value: ("fetched" if kind in fetched_now else "held") if state is DayState.FETCHED else state.value
            for kind, state in states.items()
        }
        return DayReport(day, self.day_status(day, self._today()), kinds)

    def _fetch_one(self, kind: FileKind, fmt: FileFormat, day: date) -> bool:
        """Fetch, store, register and (small kinds) parse one file. True when it ended FETCHED."""
        url = url_for(kind, fmt, day)
        result = self._fetcher.fetch(url)  # RefusedError propagates unchanged
        if result.outcome is Outcome.NOT_FOUND:
            inside_window = (self._today() - day).days < self._grace_days
            state = DayState.PENDING if inside_window else DayState.ABSENT
            self._store.mark(kind, fmt, day, state, status=result.status, detail="not found")
            return False
        if result.outcome is not Outcome.OK:
            self._store.mark(kind, fmt, day, DayState.PENDING, status=result.status, detail=result.detail)
            return False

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
            return False
        try:
            saved = self._store.save_file(kind, fmt, day, result.body)
        except PayloadError as exc:
            self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc))
            return False
        try:
            registered = register_file(
                self._events, saved, kind=kind, fmt=fmt, day=day, url=url, fetched_at=fetched_at
            )
        except RegistrationError as exc:  # defence in depth: the pre-close check above should already have fired
            self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc))
            return False
        if kind in SMALL_KINDS:
            try:
                parsed = _PARSERS[kind](result.body, filename=filename_for(kind, fmt, day))
                register_parsed(self._events, registered, kind, parsed, day=day)
            except ParseError as exc:
                # the raw file and its nse_file item stay; only the parsed item is withheld
                self._store.mark(kind, fmt, day, DayState.FAILED, status=result.status, detail=str(exc))
                return False
        self._store.mark(
            kind,
            fmt,
            day,
            DayState.FETCHED,
            status=result.status,
            sha256=saved.sha256,
            path=str(saved.path),
        )
        return True

    # ---- status, from the manifest only ----

    def day_status(self, day: date, today: date) -> DayStatus:
        states = self._kind_states(day)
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
            if all(states[k] is DayState.ABSENT for k in SMALL_KINDS):
                return DayStatus.NO_SESSION
        return DayStatus.PENDING

    def kind_states(self, day: date) -> dict[FileKind, DayState]:
        """One folded state per kind from the manifest (no network); the public face of ``_kind_states``."""
        return self._kind_states(day)

    def _kind_states(self, day: date) -> dict[FileKind, DayState]:
        """One state per kind, folded across its formats (overlap days publish two).

        FETCHED if any format is; ABSENT only if every format is; FAILED if any is (and none FETCHED); else PENDING.
        """
        rows: dict[tuple[FileKind, FileFormat], ManifestRow] = {(r.kind, r.fmt): r for r in self._store.rows(day, day)}
        states: dict[FileKind, DayState] = {}
        for kind in FileKind:
            formats = [rows[(kind, fmt)].state if (kind, fmt) in rows else None for fmt in formats_for(kind, day)]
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
