"""NSE archive catalog: where each daily file lives, which formats exist when, and its time rules.

Pure functions of the date. Nothing here reads the wall clock or the network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Iterator
from zoneinfo import ZoneInfo

BASE_URL = "https://nsearchives.nseindia.com/content/"

# First session published in the new (UDiFF) format, and the last one still published in the old format.
NEW_FIRST_DAY = date(2024, 6, 28)
OLD_LAST_DAY = date(2024, 7, 5)

IST = ZoneInfo("Asia/Kolkata")
EVENT_TIME_IST = time(15, 30)  # market close
AVAILABILITY_BOUND_IST = time(8, 0)  # assumed: a day's files are on the archive by 08:00 IST next day

_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


class FileKind(str, Enum):
    CASH = "cash"
    FNO = "fno"
    PARTICIPANT_OI = "participant_oi"
    INDEX_CLOSE = "index_close"


class FileFormat(str, Enum):
    OLD = "old"
    NEW = "new"
    PLAIN = "plain"


SMALL_KINDS = (FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE)


def formats_for(kind: FileKind, day: date) -> tuple[FileFormat, ...]:
    """Formats to try for a kind on a day, preferred first."""
    if kind in SMALL_KINDS:
        return (FileFormat.PLAIN,)
    if day < NEW_FIRST_DAY:
        return (FileFormat.OLD,)
    if day <= OLD_LAST_DAY:
        return (FileFormat.NEW, FileFormat.OLD)
    return (FileFormat.NEW,)


def _path_and_name(kind: FileKind, fmt: FileFormat, day: date) -> tuple[str, str]:
    mon = _MONTHS[day.month - 1]
    ddmmyyyy = f"{day.day:02d}{day.month:02d}{day.year:04d}"
    yyyymmdd = f"{day.year:04d}{day.month:02d}{day.day:02d}"
    if kind is FileKind.PARTICIPANT_OI and fmt is FileFormat.PLAIN:
        return "nsccl/", f"fao_participant_oi_{ddmmyyyy}.csv"
    if kind is FileKind.INDEX_CLOSE and fmt is FileFormat.PLAIN:
        return "indices/", f"ind_close_all_{ddmmyyyy}.csv"
    if kind is FileKind.CASH and fmt is FileFormat.OLD:
        return (
            f"historical/EQUITIES/{day.year:04d}/{mon}/",
            f"cm{day.day:02d}{mon}{day.year:04d}bhav.csv.zip",
        )
    if kind is FileKind.CASH and fmt is FileFormat.NEW:
        return "cm/", f"BhavCopy_NSE_CM_0_0_0_{yyyymmdd}_F_0000.csv.zip"
    if kind is FileKind.FNO and fmt is FileFormat.OLD:
        return (
            f"historical/DERIVATIVES/{day.year:04d}/{mon}/",
            f"fo{day.day:02d}{mon}{day.year:04d}bhav.csv.zip",
        )
    if kind is FileKind.FNO and fmt is FileFormat.NEW:
        return "fo/", f"BhavCopy_NSE_FO_0_0_0_{yyyymmdd}_F_0000.csv.zip"
    raise ValueError(f"no NSE archive file for kind={kind.value} format={fmt.value}")


def url_for(kind: FileKind, fmt: FileFormat, day: date) -> str:
    path, name = _path_and_name(kind, fmt, day)
    return f"{BASE_URL}{path}{name}"


def filename_for(kind: FileKind, fmt: FileFormat, day: date) -> str:
    return _path_and_name(kind, fmt, day)[1]


def event_time_for(day: date) -> datetime:
    """The trading day's close, 15:30 IST, as a UTC-aware datetime."""
    return datetime.combine(day, EVENT_TIME_IST, tzinfo=IST).astimezone(timezone.utc)


def assumed_available_time(day: date) -> datetime:
    """Upper bound on when the day's files are public: 08:00 IST on the next calendar day, as UTC."""
    return datetime.combine(day + timedelta(days=1), AVAILABILITY_BOUND_IST, tzinfo=IST).astimezone(
        timezone.utc
    )


def weekdays(start: date, end: date) -> Iterator[date]:
    """Monday to Friday between start and end inclusive. No holiday logic."""
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)
