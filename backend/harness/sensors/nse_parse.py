"""Parsers for the two small NSE archive files, and their event-store items.

``parse_participant_oi`` reads the FAO participant-wise open interest file; ``parse_index_close`` reads the
all-indices close file. Both are strict: an unexpected header, a missing or surprising row, or a value that is not
a plain number raises ``ParseError`` naming the file, so a format change is loud instead of silently wrong.

Decoding here is for parsing only. The raw bytes are stored untouched elsewhere (``nse_archive_store``). No
wall-clock reads: every time comes from the file or from the caller.
"""

from __future__ import annotations

import csv
import math
import re
from datetime import date
from typing import Any

from harness.sensors.nse_catalog import FileKind, event_time_for
from harness.sensors.nse_register import SOURCE, RegisteredFile
from harness.store import EventStore


class ParseError(ValueError):
    """A file does not have the layout or the values the parser expects."""


_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}

_INT_RE = re.compile(r"[+-]?\d+", re.ASCII)
_FLOAT_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)", re.ASCII)
_TITLE_DATE_RE = re.compile(r"\bas\s+on\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{1,2})\s*,\s*(\d{4})\b", re.ASCII)
_INDEX_DATE_RE = re.compile(r"(\d{2})-(\d{2})-(\d{4})", re.ASCII)

_PARTICIPANT_COLUMNS = (
    "future_index_long",
    "future_index_short",
    "future_stock_long",
    "future_stock_short",
    "option_index_call_long",
    "option_index_put_long",
    "option_index_call_short",
    "option_index_put_short",
    "option_stock_call_long",
    "option_stock_put_long",
    "option_stock_call_short",
    "option_stock_put_short",
    "total_long_contracts",
    "total_short_contracts",
)
_PARTICIPANT_HEADER = ("Client Type",) + tuple(" ".join(c.split("_")).title() for c in _PARTICIPANT_COLUMNS)
_PARTICIPANTS = ("Client", "DII", "FII", "Pro", "TOTAL")

_INDEX_HEADER = (
    "Index Name",
    "Index Date",
    "Open Index Value",
    "High Index Value",
    "Low Index Value",
    "Closing Index Value",
    "Points Change",
    "Change(%)",
    "Volume",
    "Turnover (Rs. Cr.)",
    "P/E",
    "P/B",
    "Div Yield",
)
_INDEX_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "points_change",
    "pct_change",
    "volume",
    "turnover_cr",
    "pe",
    "pb",
    "div_yield",
)


def _decode(body: bytes, filename: str) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ParseError(f"{filename}: not valid UTF-8 text ({exc.reason})") from exc


def _clean(cell: str) -> str:
    """Collapse every run of whitespace, TABs included, so ' Future Stock Short\\t' reads 'Future Stock Short'."""
    return " ".join(cell.split())


def _rows(lines: list[str], filename: str) -> list[list[str]]:
    """CSV rows with blank lines and all-empty rows dropped. A malformed CSV (csv.Error) is a ParseError."""
    try:
        return [row for row in csv.reader(lines) if any(cell.strip() for cell in row)]
    except csv.Error as exc:
        raise ParseError(f"{filename}: not readable as CSV ({exc})") from exc


def _trim_trailing_empty(row: list[str]) -> list[str]:
    cells = list(row)
    while cells and not cells[-1].strip():
        cells.pop()
    return cells


def _int(cell: str, *, filename: str, where: str) -> int:
    text = cell.strip()
    if not _INT_RE.fullmatch(text):
        raise ParseError(f"{filename}: {where}: {cell!r} is not a whole number")
    try:
        return int(text)
    except ValueError as exc:  # e.g. more digits than int() will convert
        raise ParseError(f"{filename}: {where}: {text[:20]!r}... cannot be read as a whole number") from exc


def _optional_float(cell: str, *, filename: str, where: str) -> float | None:
    text = cell.strip()
    if text in ("", "-"):
        return None
    if not _FLOAT_RE.fullmatch(text):
        raise ParseError(f"{filename}: {where}: {cell!r} is not a number")
    value = float(text)
    if not math.isfinite(value):
        raise ParseError(f"{filename}: {where}: {text[:20]!r}... is too large to be a finite number")
    return value


def parse_participant_oi(body: bytes, *, filename: str) -> dict:
    """``{"trading_date": "YYYY-MM-DD", "participants": {"Client": {column: int}, ... "TOTAL": {...}}}``."""
    lines = [line for line in _decode(body, filename).splitlines() if line.strip()]
    if len(lines) < 2:
        raise ParseError(f"{filename}: expected a title row and a header row, found {len(lines)} non-blank line(s)")

    title = lines[0]
    match = _TITLE_DATE_RE.search(title)
    month = _MONTHS.get(match.group(1).lower()) if match else None
    if match is None or month is None or not title.lstrip('" ').startswith("Participant wise Open Interest"):
        raise ParseError(f"{filename}: unexpected title row (no 'as on Mon DD,YYYY' date): {title.strip()!r}")
    try:
        trading_date = date(int(match.group(3)), month, int(match.group(2)))
    except ValueError as exc:
        raise ParseError(f"{filename}: impossible date in title row {title.strip()!r}") from exc

    rows = _rows(lines[1:], filename)
    if not rows:
        raise ParseError(f"{filename}: no header row after the title row")
    header = tuple(_clean(cell) for cell in _trim_trailing_empty(rows[0]))
    if header != _PARTICIPANT_HEADER:
        raise ParseError(f"{filename}: unexpected header {','.join(header)!r}")

    participants: dict[str, dict[str, int]] = {}
    for row in rows[1:]:
        cells = _trim_trailing_empty(row)
        label = _clean(cells[0]) if cells else ""
        if label not in _PARTICIPANTS:
            raise ParseError(f"{filename}: unexpected participant row {label!r}")
        if label in participants:
            raise ParseError(f"{filename}: participant {label!r} appears twice")
        if len(cells) != len(_PARTICIPANT_HEADER):
            raise ParseError(
                f"{filename}: row {label!r} has {len(cells) - 1} values, expected {len(_PARTICIPANT_COLUMNS)}"
            )
        participants[label] = {
            column: _int(cell, filename=filename, where=f"row {label!r}, column {column!r}")
            for column, cell in zip(_PARTICIPANT_COLUMNS, cells[1:])
        }
    missing = [p for p in _PARTICIPANTS if p not in participants]
    if missing:
        raise ParseError(f"{filename}: missing participant row(s) {', '.join(missing)}")
    # Canonical order, whatever the file's.
    return {
        "trading_date": f"{trading_date:%Y-%m-%d}",
        "participants": {p: participants[p] for p in _PARTICIPANTS},
    }


def _index_date(cell: str, *, filename: str, name: str) -> date:
    match = _INDEX_DATE_RE.fullmatch(cell.strip())
    if match is None:
        raise ParseError(f"{filename}: index {name!r}: date {cell!r} is not DD-MM-YYYY")
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError as exc:
        raise ParseError(f"{filename}: index {name!r}: impossible date {cell!r}") from exc


def parse_index_close(body: bytes, *, filename: str) -> dict:
    """``{"trading_date": "YYYY-MM-DD", "indices": {name: {open, high, low, close, ...}}}``; ``-``/blank is None."""
    lines = _decode(body, filename).splitlines()
    rows = _rows(lines, filename)
    if not rows:
        raise ParseError(f"{filename}: no header row (the file is empty or has only blank lines)")
    header = tuple(_clean(cell) for cell in _trim_trailing_empty(rows[0]))
    if header != _INDEX_HEADER:
        raise ParseError(f"{filename}: unexpected header {','.join(header)!r}")
    if len(rows) == 1:
        raise ParseError(f"{filename}: no data rows after the header")

    trading_date: date | None = None
    indices: dict[str, dict[str, Any]] = {}
    for row in rows[1:]:
        cells = list(row)
        # Tolerate trailing-comma variants, but never a short row.
        if len(cells) > len(_INDEX_HEADER) and not any(c.strip() for c in cells[len(_INDEX_HEADER):]):
            cells = cells[: len(_INDEX_HEADER)]
        name = _clean(cells[0]) if cells else ""
        if len(cells) != len(_INDEX_HEADER):
            raise ParseError(f"{filename}: index {name!r}: {len(cells)} cells, expected {len(_INDEX_HEADER)}")
        if not name:
            raise ParseError(f"{filename}: a data row has no index name")
        row_date = _index_date(cells[1], filename=filename, name=name)
        if trading_date is None:
            trading_date = row_date
        elif row_date != trading_date:
            raise ParseError(
                f"{filename}: index {name!r}: date {row_date:%Y-%m-%d} differs from {trading_date:%Y-%m-%d}"
            )
        values = {
            field: _optional_float(cell, filename=filename, where=f"index {name!r}, column {field!r}")
            for field, cell in zip(_INDEX_FIELDS, cells[2:])
        }
        if name in indices:
            if indices[name] != values:
                # Never overwrite silently: two different rows for one index cannot both be right.
                raise ParseError(
                    f"{filename}: index {name!r} appears twice with different values: "
                    f"{indices[name]!r} vs {values!r}"
                )
            continue  # an identical repeat adds nothing; keep the first
        indices[name] = values
    assert trading_date is not None  # at least one data row
    return {"trading_date": f"{trading_date:%Y-%m-%d}", "indices": indices}


_PARSED_KINDS = {FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE}


def register_parsed(
    events: EventStore,
    registered: RegisteredFile,
    kind: FileKind,
    parsed: dict,
    *,
    day: date,
) -> bool:
    """Add the parsed content as its own item, with the file item's event time, availability and source.

    The item kind is ``kind.value``; the key is ``"{day}|{file hash prefix}"`` so a revised file gets its own item
    and a replay clock before the revision keeps seeing the original. Returns False if the item already exists.
    """
    if kind not in _PARSED_KINDS:
        raise ValueError(f"no parsed item for file kind {kind.value!r}")
    if registered.key.split("|", 1)[0] != kind.value:
        raise ValueError(f"file key {registered.key!r} is not a {kind.value} file")
    if parsed.get("trading_date") != f"{day:%Y-%m-%d}":
        raise ParseError(
            f"{kind.value}: file registered for {day:%Y-%m-%d} contains trading date {parsed.get('trading_date')!r}"
        )
    return events.add(
        kind.value,
        f"{day:%Y-%m-%d}|{registered.key.rsplit('|', 1)[1]}",
        event_time_for(day),
        registered.available_time,
        {**parsed, "file_key": registered.key},
        source=SOURCE,
    )
