"""NSE archive store: validates a downloaded payload, keeps the raw bytes untouched, and tracks each day's state.

Files are the source of truth and are never re-encoded: what the archive served is what lands on disk, hashed
with SHA-256 over those same bytes. The files are private to this system (never exposed, never redistributed).

The manifest (table ``nse_manifest``) records, per (kind, format, trading date), whether the file was fetched,
is still pending, is absent upstream, or failed. It uses its own declarative base so it never registers on the
event store's metadata.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy import Date, Integer, String, UniqueConstraint, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from harness.sensors.nse_catalog import FileFormat, FileKind, filename_for

_BOM = b"\xef\xbb\xbf"
_HEAD_BYTES = 16384  # enough for the header line and the first data row of every file seen so far

# Header text observed on real files for 2024-06-28 (checked before these markers were pinned).
# Zip kinds: the CSV member's first line must start with this.
_ZIP_HEADERS: dict[tuple[FileKind, FileFormat], str] = {
    (FileKind.CASH, FileFormat.OLD): "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,",
    (FileKind.CASH, FileFormat.NEW): "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,",
    (FileKind.FNO, FileFormat.OLD): "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,",
    (FileKind.FNO, FileFormat.NEW): "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,",
}
# The new cash and F&O headers are identical; the Sgmt column of the first data row tells them apart.
_NEW_SEGMENT = {FileKind.CASH: "CM", FileKind.FNO: "FO"}
_SGMT_INDEX = 2
# The new format's first column (TradDt) is the trading date as YYYY-MM-DD (pinned from the 2024-06-28 rows the
# tests copy). The old format's TIMESTAMP column is not checked: no real old-format data row is pinned in the repo,
# so its date format is not guessed.
_TRADE_DATE_INDEX = 0

# Plain kinds: the file's first line (index close) or first two lines (participant OI) must match.
_INDEX_CLOSE_HEADER = "Index Name,Index Date,Open Index Value,"
_PARTICIPANT_TITLE = "Participant wise Open Interest"  # first line, wrapped in doubled quotes on the real file
_PARTICIPANT_HEADER = "Client Type,Future Index Long,"  # second line

_LINE_BREAK = re.compile(rb"\r\n|\n|\r")


class PayloadError(ValueError):
    """A downloaded body is not the file it should be (HTML page, empty, truncated, wrong header)."""


def _fail(kind: FileKind, fmt: FileFormat, problem: str) -> PayloadError:
    return PayloadError(f"{kind.value} ({fmt.value}): {problem}")


def _lines(head: bytes) -> list[str]:
    if head.startswith(_BOM):
        head = head[len(_BOM) :]
    return [line.decode("utf-8", errors="replace") for line in _LINE_BREAK.split(head)]


def _validate_zip(kind: FileKind, fmt: FileFormat, body: bytes, expected: str, day: Optional[date]) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except (zipfile.BadZipFile, ValueError, EOFError) as exc:
        hint = " (looks like an HTML page)" if body.lstrip()[:1] == b"<" else ""
        raise _fail(kind, fmt, f"not a readable zip archive{hint}: {exc}") from None
    with archive:
        csv_members = [m for m in archive.namelist() if m.lower().endswith(".csv")]
        if len(csv_members) != 1:
            raise _fail(kind, fmt, f"zip must hold exactly one .csv member, found {len(csv_members)}")
        try:
            bad = archive.testzip()
            if bad is not None:
                raise _fail(kind, fmt, f"zip member {bad!r} fails its CRC check")
            with archive.open(csv_members[0]) as member:
                head = member.read(_HEAD_BYTES)
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError) as exc:
            raise _fail(kind, fmt, f"zip is truncated or corrupt: {exc}") from None
    lines = _lines(head)
    if not head.strip():
        raise _fail(kind, fmt, "empty CSV member")
    if not lines[0].startswith(expected):
        raise _fail(kind, fmt, f"unexpected CSV header, wanted a line starting {expected!r}, got {lines[0][:80]!r}")
    data = _data_rows(kind, fmt, lines[1:])
    if fmt is FileFormat.NEW:
        cells = data[0].split(",")
        want = _NEW_SEGMENT[kind]
        if len(cells) <= _SGMT_INDEX:
            raise _fail(kind, fmt, f"first data row is too short to read the segment: {data[0][:80]!r}")
        if cells[_SGMT_INDEX] != want:
            raise _fail(kind, fmt, f"first data row is segment {cells[_SGMT_INDEX]!r}, wanted {want!r}")
        if day is not None and cells[_TRADE_DATE_INDEX] != f"{day:%Y-%m-%d}":
            raise _fail(
                kind,
                fmt,
                f"first data row is dated {cells[_TRADE_DATE_INDEX]!r}, but the file is filed under {day:%Y-%m-%d}",
            )


def _data_rows(kind: FileKind, fmt: FileFormat, after_header: list[str]) -> list[str]:
    """The non-blank lines after the header row; a file with none is a truncated or empty file, not data."""
    rows = [line for line in after_header if line.strip()]
    if not rows:
        raise _fail(kind, fmt, "no data rows after the header")
    return rows


def _validate_plain(kind: FileKind, fmt: FileFormat, body: bytes) -> None:
    if body.lstrip()[:1] == b"<":
        raise _fail(kind, fmt, "body is an HTML page, not a CSV file")
    lines = _lines(body[:_HEAD_BYTES])
    if kind is FileKind.INDEX_CLOSE:
        if not lines[0].startswith(_INDEX_CLOSE_HEADER):
            raise _fail(
                kind, fmt, f"unexpected header, wanted a line starting {_INDEX_CLOSE_HEADER!r}, got {lines[0][:80]!r}"
            )
        _data_rows(kind, fmt, lines[1:])
        return
    # participant OI: a title line (doubled quotes on the real file), then the column header
    if not lines[0].lstrip('"').startswith(_PARTICIPANT_TITLE):
        raise _fail(kind, fmt, f"unexpected title line, wanted {_PARTICIPANT_TITLE!r}, got {lines[0][:80]!r}")
    if len(lines) < 2 or not lines[1].startswith(_PARTICIPANT_HEADER):
        raise _fail(kind, fmt, f"unexpected header, wanted a second line starting {_PARTICIPANT_HEADER!r}")
    _data_rows(kind, fmt, lines[2:])


def validate_payload(kind: FileKind, fmt: FileFormat, body: bytes, *, day: Optional[date] = None) -> None:
    """Raise PayloadError unless ``body`` looks like the real file for this kind and format.

    With ``day``, a new-format cash or F&O file must also carry that trading date in its first data row.
    """
    if not body:
        raise _fail(kind, fmt, "empty body")
    if kind in (FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE):
        if fmt is not FileFormat.PLAIN:
            raise _fail(kind, fmt, "no such archive file")
        _validate_plain(kind, fmt, body)
        return
    expected = _ZIP_HEADERS.get((kind, fmt))
    if expected is None:
        raise _fail(kind, fmt, "no such archive file")
    _validate_zip(kind, fmt, body, expected, day)


class DayState(str, Enum):
    FETCHED = "fetched"
    PENDING = "pending"  # not published yet, or a transient problem; try again
    ABSENT = "absent"  # the archive says there is no such file (holiday, or never published)
    FAILED = "failed"  # tried and could not get a valid file


@dataclass(frozen=True)
class SavedFile:
    path: Path
    sha256: str
    bytes: int
    is_revision: bool


@dataclass(frozen=True)
class ManifestRow:
    kind: FileKind
    fmt: FileFormat
    day: date
    state: DayState
    attempts: int
    last_status: Optional[int]
    last_detail: str
    sha256: Optional[str]
    path: Optional[str]


class _ManifestBase(DeclarativeBase):
    """The manifest's own metadata; nothing here is registered on the event store's Base."""


class _ManifestRow(_ManifestBase):
    __tablename__ = "nse_manifest"
    __table_args__ = (UniqueConstraint("kind", "format", "trading_date", name="uq_nse_manifest_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    fmt: Mapped[str] = mapped_column("format", String, nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    state: Mapped[str] = mapped_column(String, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_detail: Mapped[str] = mapped_column(String, nullable=False, default="")
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    path: Mapped[Optional[str]] = mapped_column(String, nullable=True)


def _view(row: _ManifestRow) -> ManifestRow:
    return ManifestRow(
        kind=FileKind(row.kind),
        fmt=FileFormat(row.fmt),
        day=row.trading_date,
        state=DayState(row.state),
        attempts=row.attempts,
        last_status=row.last_status,
        last_detail=row.last_detail,
        sha256=row.sha256,
        path=row.path,
    )


def _sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_atomic(path: Path, body: bytes) -> None:
    """Write via a temp file in the same directory, then os.replace, so readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ArchiveStore:
    def __init__(self, root: Path, session_factory: Callable[[], Session]):
        self.root = Path(root)
        self._session_factory = session_factory
        with session_factory() as session:
            _ManifestBase.metadata.create_all(session.get_bind())

    # ---- raw files ----

    def save_file(self, kind: FileKind, fmt: FileFormat, day: date, body: bytes) -> SavedFile:
        """Validate, then write the exact bytes. Different bytes for an existing name become a revision."""
        validate_payload(kind, fmt, body, day=day)
        sha = hashlib.sha256(body).hexdigest()
        name = filename_for(kind, fmt, day)
        base = self.root / kind.value / f"{day.year:04d}" / name

        if not base.exists():
            _write_atomic(base, body)
            return SavedFile(base, sha, len(body), False)
        if _sha256_of_file(base) == sha:
            return SavedFile(base, sha, len(body), False)

        revision = base.with_name(f"{name}.{sha[:8]}")
        if not revision.exists():
            _write_atomic(revision, body)
        elif _sha256_of_file(revision) != sha:
            raise FileExistsError(f"{revision} exists with different content")
        return SavedFile(revision, sha, len(body), True)

    # ---- manifest ----

    def mark(
        self,
        kind: FileKind,
        fmt: FileFormat,
        day: date,
        state: DayState,
        *,
        status: Optional[int] = None,
        detail: str = "",
        sha256: Optional[str] = None,
        path: Optional[str] = None,
    ) -> None:
        """Upsert the day's row and count the attempt. A sha256 or path of None keeps the stored value."""
        for attempt in (1, 2):
            try:
                with self._session_factory() as session:
                    row = self._find(session, kind, fmt, day)
                    if row is None:
                        row = _ManifestRow(kind=kind.value, fmt=fmt.value, trading_date=day, attempts=0)
                        session.add(row)
                    row.state = DayState(state).value
                    row.attempts += 1
                    row.last_status = status
                    row.last_detail = detail
                    if sha256 is not None:
                        row.sha256 = sha256
                    if path is not None:
                        row.path = path
                    session.commit()
                return
            except IntegrityError:
                if attempt == 2:  # a concurrent writer created the row first; the retry updates it
                    raise

    def reopen(self, kind: FileKind, fmt: FileFormat, day: date, *, detail: str) -> None:
        """Set an existing row back to PENDING without counting an attempt (a decision taken back, not a request)."""
        with self._session_factory() as session:
            row = self._find(session, kind, fmt, day)
            if row is None:
                return
            row.state = DayState.PENDING.value
            row.last_detail = detail
            session.commit()

    def settle(self, kind: FileKind, fmt: FileFormat, day: date, *, detail: str) -> None:
        """Set a PENDING row to ABSENT without counting an attempt (its request was already counted when marked).

        Any other state is left alone: a row fetched or failed since is never turned into an absence.
        """
        with self._session_factory() as session:
            row = self._find(session, kind, fmt, day)
            if row is None or row.state != DayState.PENDING.value:
                return
            row.state = DayState.ABSENT.value
            row.last_detail = detail
            session.commit()

    def get(self, kind: FileKind, fmt: FileFormat, day: date) -> Optional[ManifestRow]:
        with self._session_factory() as session:
            row = self._find(session, kind, fmt, day)
            return _view(row) if row is not None else None

    def rows(self, start: date, end: date) -> list[ManifestRow]:
        """Rows with start <= day <= end, ordered by day, kind, then format."""
        with self._session_factory() as session:
            found = session.scalars(
                select(_ManifestRow)
                .where(_ManifestRow.trading_date >= start, _ManifestRow.trading_date <= end)
                .order_by(_ManifestRow.trading_date, _ManifestRow.kind, _ManifestRow.fmt)
            ).all()
            return [_view(r) for r in found]

    @staticmethod
    def _find(session: Session, kind: FileKind, fmt: FileFormat, day: date) -> Optional[_ManifestRow]:
        return session.scalars(
            select(_ManifestRow).where(
                _ManifestRow.kind == kind.value,
                _ManifestRow.fmt == fmt.value,
                _ManifestRow.trading_date == day,
            )
        ).first()
