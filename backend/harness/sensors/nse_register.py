"""Registers archived NSE files in the event store with honest availability times.

Point-in-time rule: a replay clock must never see a file before it was public. A file fetched long after the fact
(a backfill) is stamped with the assumed bound (08:00 IST on the next calendar day), not with the fetch time and
never with the event time. A file fetched before the bound was demonstrably public by then, so its fetch time is
used. A revision (changed bytes for an already-registered day) did not exist before we saw it, so it is always
stamped with the fetch time. Registering the same file again reports the stored item's times, not new ones.
No wall-clock reads here: the fetch time is a parameter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal

from harness.sensors.nse_archive_store import SavedFile
from harness.sensors.nse_catalog import FileFormat, FileKind, assumed_available_time, event_time_for
from harness.store import EventStore

ITEM_KIND = "nse_file"
SOURCE = "nse_archive"
_HASH_PREFIX = 16
_FAR_FUTURE = datetime(9999, 12, 31, tzinfo=timezone.utc)  # a read cutoff that excludes nothing

Availability = Literal["observed", "assumed"]


class RegistrationError(ValueError):
    """A file cannot be registered honestly (it claims to be fetched before it could exist)."""


@dataclass(frozen=True)
class RegisteredFile:
    key: str
    available_time: datetime
    availability: str
    added: bool


def _require_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def availability_for(day: date, fetched_at: datetime) -> tuple[datetime, Availability]:
    """The earlier of ``fetched_at`` and the assumed bound; ``observed`` when the fetch is not later than the bound."""
    fetched = _require_aware(fetched_at, "fetched_at")
    bound = assumed_available_time(day)
    if fetched <= bound:
        return fetched, "observed"
    return bound, "assumed"


def register_file(
    events: EventStore,
    saved: SavedFile,
    *,
    kind: FileKind,
    fmt: FileFormat,
    day: date,
    url: str,
    fetched_at: datetime,
) -> RegisteredFile:
    """Add one archived file to the event store. A revision is observed at ``fetched_at`` regardless of the bound."""
    fetched = _require_aware(fetched_at, "fetched_at")
    event_time = event_time_for(day)
    if fetched < event_time:
        # NSE publishes a day's files after the close, so an earlier fetch means a wrong day, a stale or partial
        # file under that date, or a skewed clock. Storing it would show a replay the close before it happened.
        raise RegistrationError(
            f"{kind.value} ({fmt.value}) for {day:%Y-%m-%d}: fetched_at {fetched.isoformat()} is earlier than "
            f"the trading day's close {event_time.isoformat()}"
        )
    if saved.is_revision:
        available_time, availability = fetched, "observed"
    else:
        available_time, availability = availability_for(day, fetched)

    key = f"{kind.value}|{fmt.value}|{day:%Y-%m-%d}|{saved.sha256[:_HASH_PREFIX]}"
    payload = {
        "kind": kind.value,
        "format": fmt.value,
        "trading_date": f"{day:%Y-%m-%d}",
        "url": url,
        "sha256": saved.sha256,
        "bytes": saved.bytes,
        "path": str(saved.path),
        "fetched_at": fetched.isoformat(),
        "availability": availability,
        "terms_status": "unreviewed",
    }
    added = events.add(
        ITEM_KIND, key, event_time, available_time, payload, source=SOURCE
    )
    if not added:
        # A repeat (a re-run after a crash, or a revision seen again) must not report times that differ from the
        # stored item: whatever is derived from this file (its parsed item) has to match what a replay sees.
        stored = events.latest(ITEM_KIND, _FAR_FUTURE, key_prefix=key)
        if stored is not None:
            available_time = stored.available_time
            availability = stored.payload.get("availability", availability)
    return RegisteredFile(key=key, available_time=available_time, availability=availability, added=added)
