"""Archive store: payload validation, raw-file writes (byte for byte), and the manifest.

Fixtures are tiny synthetic files that carry the real header lines observed on the NSE archive.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest

from harness.sensors.nse_archive_store import (
    ArchiveStore,
    DayState,
    ManifestRow,
    PayloadError,
    SavedFile,
    validate_payload,
)
from harness.sensors.nse_catalog import FileFormat, FileKind, filename_for
from harness.store import make_session_factory

DAY = date(2024, 6, 28)

_UDIFF_HEADER = (
    "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,"
    "StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,"
    "SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,"
    "Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4"
)
_CASH_OLD_HEADER = "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,"
_FNO_OLD_HEADER = (
    "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,"
    "OPEN_INT,CHG_IN_OI,TIMESTAMP,"
)
_INDEX_HEADER = (
    "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,"
    "Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield"
)
_PARTICIPANT_TITLE = (
    '""Participant wise Open Interest (no. of contracts) in Equity Derivatives as on Jun 28,2024"",,,,,,,,,,,,,,'
)
_PARTICIPANT_HEADER = "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\t,Option Index Call Long"

CASH_NEW_ROW = "2024-06-28,2024-06-28,CM,NSE,STK,19300,INE0PQ001012,VISHNUINFR,SM,,,,,VISHNUSURYA,204.55"
FNO_NEW_ROW = "2024-06-28,2024-06-28,FO,NSE,STO,114310,,IGL,,2024-07-25,2024-07-25,530.00,PE,IGL24JUL530PE,40.05"


_ZIP_TIME = (2024, 1, 1, 0, 0, 0)  # every test zip carries this member time, never the current one


def zip_members(*members: tuple[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    """A zip of the given members, byte for byte the same whenever it is built (fixed time and attributes)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = compression
            info.create_system = 3
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    return buf.getvalue()


def make_zip(member: str, text: str, nl: str = "\n") -> bytes:
    return zip_members((member, text.replace("\n", nl).encode("utf-8")))


def valid_payloads() -> list[tuple[FileKind, FileFormat, bytes]]:
    return [
        (FileKind.CASH, FileFormat.OLD, make_zip("cm28JUN2024bhav.csv", _CASH_OLD_HEADER + "\nAAA,EQ,1\n")),
        (
            FileKind.CASH,
            FileFormat.NEW,
            make_zip("BhavCopy_NSE_CM_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER + "\n" + CASH_NEW_ROW + "\n"),
        ),
        (FileKind.FNO, FileFormat.OLD, make_zip("fo28JUN2024bhav.csv", _FNO_OLD_HEADER + "\nFUTSTK,A,1\n")),
        (
            FileKind.FNO,
            FileFormat.NEW,
            make_zip("BhavCopy_NSE_FO_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER + "\n" + FNO_NEW_ROW + "\n"),
        ),
        (
            FileKind.PARTICIPANT_OI,
            FileFormat.PLAIN,
            (_PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER + "\r\nCLIENT,1,2\r\n").encode("utf-8"),
        ),
        (
            FileKind.INDEX_CLOSE,
            FileFormat.PLAIN,
            (_INDEX_HEADER + "\nNifty 50,28-06-2024,24085.9\n").encode("utf-8"),
        ),
    ]


@pytest.fixture
def store(tmp_path: Path) -> ArchiveStore:
    return ArchiveStore(tmp_path / "archive", make_session_factory("sqlite://"))


# ---- validation ----------------------------------------------------------------------------------------------


def test_valid_zip_and_plain_files_pass_validation():
    for kind, fmt, body in valid_payloads():
        validate_payload(kind, fmt, body)  # must not raise


def test_html_error_page_with_200_is_rejected():
    html = b"<!DOCTYPE html><html><head><title>Access Denied</title></head><body>Denied</body></html>"
    for kind, fmt, _ in valid_payloads():
        with pytest.raises(PayloadError) as err:
            validate_payload(kind, fmt, html)
        assert kind.value in str(err.value)


def test_empty_body_and_truncated_zip_are_rejected():
    zipped = valid_payloads()[1][2]
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.NEW, b"")
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.NEW, zipped[: len(zipped) // 2])
    with pytest.raises(PayloadError, match="index_close"):
        validate_payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, b"")


def test_corrupt_zip_member_is_rejected():
    member = "cm28JUN2024bhav.csv"
    body = bytearray(make_zip(member, _CASH_OLD_HEADER + "\n" + "AAA,EQ,1\n" * 50))
    body[30 + len(member) + 3] ^= 0xFF  # a byte inside the compressed member; the central directory stays intact
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.OLD, bytes(body))


def test_zip_with_no_or_several_csv_members_is_rejected():
    header = (_CASH_OLD_HEADER + "\n").encode()
    two = zip_members(("a.csv", header), ("b.csv", header), compression=zipfile.ZIP_STORED)
    with pytest.raises(PayloadError, match="exactly one"):
        validate_payload(FileKind.CASH, FileFormat.OLD, two)
    none = zip_members(("readme.txt", b"hello"), compression=zipfile.ZIP_STORED)
    with pytest.raises(PayloadError, match="exactly one"):
        validate_payload(FileKind.CASH, FileFormat.OLD, none)


def test_wrong_header_is_rejected_naming_the_kind():
    # An F&O file served where a cash file was asked for, in both formats.
    fno_old = valid_payloads()[2][2]
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.OLD, fno_old)
    # Old-format header where the new format is expected.
    cash_old = valid_payloads()[0][2]
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.NEW, cash_old)
    # A new-format cash file served as F&O: same header, but the Sgmt column says CM.
    cash_new = valid_payloads()[1][2]
    with pytest.raises(PayloadError, match="fno"):
        validate_payload(FileKind.FNO, FileFormat.NEW, cash_new)
    # Plain kinds swapped.
    index_close = valid_payloads()[5][2]
    with pytest.raises(PayloadError, match="participant_oi"):
        validate_payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, index_close)
    participant = valid_payloads()[4][2]
    with pytest.raises(PayloadError, match="index_close"):
        validate_payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, participant)
    with pytest.raises(PayloadError, match="participant_oi"):
        validate_payload(
            FileKind.PARTICIPANT_OI, FileFormat.PLAIN, (_PARTICIPANT_TITLE + "\r\nSomething,Else\r\n").encode()
        )


def test_bom_prefixed_plain_file_passes():
    bom = b"\xef\xbb\xbf"
    validate_payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, bom + (_INDEX_HEADER + "\nNifty 50,1\n").encode())
    validate_payload(
        FileKind.PARTICIPANT_OI,
        FileFormat.PLAIN,
        bom + (_PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER + "\r\nCLIENT,1\r\n").encode(),
    )


def test_bom_and_crlf_inside_a_zip_member_pass():
    body = make_zip("cm28JUN2024bhav.csv", _CASH_OLD_HEADER + "\nAAA,EQ,1\n", nl="\r\n")
    validate_payload(FileKind.CASH, FileFormat.OLD, body)
    bom = zip_members(
        ("cm28JUN2024bhav.csv", b"\xef\xbb\xbf" + _CASH_OLD_HEADER.encode() + b"\r\nAAA,EQ,1\r\n"),
        compression=zipfile.ZIP_STORED,
    )
    validate_payload(FileKind.CASH, FileFormat.OLD, bom)


def test_test_zips_are_byte_identical_whatever_the_time(monkeypatch):
    """A test zip must not carry the time it was built at (DOS times tick every 2 s: verify saw false revisions)."""
    from tests.harness.sensors.test_nse_archive import payload  # the transport's payloads are built from make_zip

    def built_at(epoch: float) -> list[bytes]:
        monkeypatch.setattr(zipfile.time, "time", lambda: epoch)
        days = (date(2024, 7, 1), date(2024, 7, 15))
        return [body for _, _, body in valid_payloads()] + [
            payload(kind, fmt, day) for day in days for kind in (FileKind.CASH, FileKind.FNO)
            for fmt in (FileFormat.OLD, FileFormat.NEW)
        ] + [zip_members(("a.csv", b"x"), ("b.csv", b"y"), compression=zipfile.ZIP_STORED)]

    early, late = built_at(946_684_800.0), built_at(1_900_000_000.0)  # 2000-01-01 and 2030-03-17

    assert early == late


def test_a_kind_and_format_with_no_archive_file_is_rejected():
    with pytest.raises(PayloadError, match="cash"):
        validate_payload(FileKind.CASH, FileFormat.PLAIN, b"whatever")


# ---- raw files -----------------------------------------------------------------------------------------------


def test_saved_bytes_are_identical_to_the_input(store: ArchiveStore, tmp_path: Path):
    body = make_zip("cm28JUN2024bhav.csv", _CASH_OLD_HEADER + "\nAAA,EQ,1\n", nl="\r\n")
    saved = store.save_file(FileKind.CASH, FileFormat.OLD, DAY, body)
    assert isinstance(saved, SavedFile)
    assert saved.path.read_bytes() == body
    assert saved.bytes == len(body)
    assert saved.is_revision is False
    assert saved.path == tmp_path / "archive" / "cash" / "2024" / "cm28JUN2024bhav.csv.zip"

    plain = (_INDEX_HEADER + "\r\nNifty 50,28-06-2024,1\r\n").encode("utf-8")
    saved_plain = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, plain)
    assert saved_plain.path.read_bytes() == plain  # CRLF survives, nothing re-encoded
    assert saved_plain.path.name == filename_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY)


def test_sha256_is_over_the_raw_bytes(store: ArchiveStore):
    import hashlib

    body = (_INDEX_HEADER + "\nNifty 50,1\n").encode("utf-8")
    saved = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, body)
    assert saved.sha256 == hashlib.sha256(body).hexdigest()


def test_an_invalid_payload_writes_nothing(store: ArchiveStore, tmp_path: Path):
    with pytest.raises(PayloadError):
        store.save_file(FileKind.CASH, FileFormat.OLD, DAY, b"<html>nope</html>")
    assert not (tmp_path / "archive").exists() or not any((tmp_path / "archive").rglob("*.zip"))


def test_saving_identical_bytes_twice_keeps_one_file(store: ArchiveStore):
    body = (_INDEX_HEADER + "\nNifty 50,1\n").encode("utf-8")
    first = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, body)
    mtime = first.path.stat().st_mtime_ns
    second = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, body)
    assert second.path == first.path
    assert second.is_revision is False
    assert second.sha256 == first.sha256
    assert first.path.stat().st_mtime_ns == mtime  # not rewritten
    assert len(list(first.path.parent.iterdir())) == 1  # no revision file, no stray temp file


def test_different_bytes_for_the_same_day_are_saved_as_a_revision_with_a_hash_suffix(store: ArchiveStore):
    one = (_INDEX_HEADER + "\nNifty 50,1\n").encode("utf-8")
    two = (_INDEX_HEADER + "\nNifty 50,2\n").encode("utf-8")
    first = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, one)
    second = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, two)
    assert second.is_revision is True
    assert second.path.name == f"{first.path.name}.{second.sha256[:8]}"
    assert first.path.read_bytes() == one  # original untouched
    assert second.path.read_bytes() == two
    # the same revision again is recognised, not duplicated; the original bytes are still not a revision
    again = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, two)
    assert again.path == second.path and again.is_revision is True
    original_again = store.save_file(FileKind.INDEX_CLOSE, FileFormat.PLAIN, DAY, one)
    assert original_again.path == first.path and original_again.is_revision is False
    assert len(list(first.path.parent.iterdir())) == 2


def test_paths_work_under_a_tmp_path_on_windows_style_roots(tmp_path: Path):
    root = tmp_path / "with space" / "ar chive" / "nested"  # spaces, nested, created on demand
    store = ArchiveStore(root, make_session_factory("sqlite://"))
    for kind, fmt, body in valid_payloads():
        saved = store.save_file(kind, fmt, DAY, body)
        assert saved.path == root / kind.value / "2024" / filename_for(kind, fmt, DAY)
        assert saved.path.read_bytes() == body
    assert not list(root.rglob("*.tmp"))


# ---- manifest ------------------------------------------------------------------------------------------------


def test_manifest_upserts_and_counts_attempts(store: ArchiveStore):
    assert store.get(FileKind.CASH, FileFormat.NEW, DAY) is None

    store.mark(FileKind.CASH, FileFormat.NEW, DAY, DayState.PENDING, status=503, detail="busy")
    row = store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert row == ManifestRow(
        kind=FileKind.CASH,
        fmt=FileFormat.NEW,
        day=DAY,
        state=DayState.PENDING,
        attempts=1,
        last_status=503,
        last_detail="busy",
        sha256=None,
        path=None,
    )

    store.mark(FileKind.CASH, FileFormat.NEW, DAY, DayState.FETCHED, status=200, sha256="ab" * 32, path="x/y.zip")
    row = store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert row.state is DayState.FETCHED
    assert row.attempts == 2
    assert row.last_status == 200
    assert row.last_detail == ""
    assert row.sha256 == "ab" * 32
    assert row.path == "x/y.zip"

    # a later failed attempt keeps the pointer to the file already on disk
    store.mark(FileKind.CASH, FileFormat.NEW, DAY, DayState.FAILED, status=500, detail="boom")
    row = store.get(FileKind.CASH, FileFormat.NEW, DAY)
    assert (row.state, row.attempts, row.sha256, row.path) == (DayState.FAILED, 3, "ab" * 32, "x/y.zip")

    # a different format of the same kind and day is its own row
    assert store.get(FileKind.CASH, FileFormat.OLD, DAY) is None


def test_manifest_rows_by_date_range_in_order(store: ArchiveStore):
    d1, d2, d3 = date(2024, 6, 26), date(2024, 6, 27), date(2024, 6, 28)
    store.mark(FileKind.INDEX_CLOSE, FileFormat.PLAIN, d3, DayState.ABSENT, status=404)
    store.mark(FileKind.CASH, FileFormat.OLD, d1, DayState.FETCHED, status=200)
    store.mark(FileKind.FNO, FileFormat.OLD, d2, DayState.FAILED, status=500)
    store.mark(FileKind.CASH, FileFormat.OLD, date(2024, 7, 1), DayState.PENDING)

    rows = store.rows(d1, d3)
    assert [(r.day, r.kind) for r in rows] == [
        (d1, FileKind.CASH),
        (d2, FileKind.FNO),
        (d3, FileKind.INDEX_CLOSE),
    ]
    assert [r.state for r in rows] == [DayState.FETCHED, DayState.FAILED, DayState.ABSENT]
    assert store.rows(d2, d2)[0].kind is FileKind.FNO
    assert store.rows(date(2025, 1, 1), date(2025, 1, 2)) == []


def test_manifest_persists_across_store_instances_and_does_not_touch_the_event_store_metadata(tmp_path: Path):
    from harness.store import Base

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    ArchiveStore(tmp_path / "a", make_session_factory(url)).mark(
        FileKind.CASH, FileFormat.OLD, DAY, DayState.FETCHED, status=200
    )
    reopened = ArchiveStore(tmp_path / "a", make_session_factory(url))
    assert reopened.get(FileKind.CASH, FileFormat.OLD, DAY).attempts == 1
    assert "nse_manifest" not in Base.metadata.tables


# ---- header-only and malformed content is not data -----------------------------------------------------------


_ZIP_HEADERS_BY_CASE = [
    (FileKind.CASH, FileFormat.OLD, "cm28JUN2024bhav.csv", _CASH_OLD_HEADER),
    (FileKind.FNO, FileFormat.OLD, "fo28JUN2024bhav.csv", _FNO_OLD_HEADER),
    (FileKind.CASH, FileFormat.NEW, "BhavCopy_NSE_CM_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER),
    (FileKind.FNO, FileFormat.NEW, "BhavCopy_NSE_FO_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER),
]


def test_empty_csv_zip_is_rejected():
    for kind, fmt, member, _ in _ZIP_HEADERS_BY_CASE:
        with pytest.raises(PayloadError, match=kind.value):
            validate_payload(kind, fmt, make_zip(member, ""))


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
@pytest.mark.parametrize("trailing_newline", [True, False])
def test_header_only_zip_is_rejected(trailing_newline: bool, nl: str):
    for kind, fmt, member, header in _ZIP_HEADERS_BY_CASE:
        text = header + ("\n" if trailing_newline else "")
        with pytest.raises(PayloadError, match=f"{kind.value}.*no data rows"):
            validate_payload(kind, fmt, make_zip(member, text, nl=nl))
    # blank lines after the header are not data either
    with pytest.raises(PayloadError, match="no data rows"):
        validate_payload(FileKind.CASH, FileFormat.OLD, make_zip("c.csv", _CASH_OLD_HEADER + "\n\n  \n"))


def test_header_only_plain_files_are_rejected():
    for text in (_INDEX_HEADER, _INDEX_HEADER + "\n", _INDEX_HEADER + "\r\n\r\n"):
        with pytest.raises(PayloadError, match="index_close.*no data rows"):
            validate_payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, text.encode())
    for text in (
        _PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER,
        _PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER + "\r\n",
        _PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER + "\r\n\r\n",
    ):
        with pytest.raises(PayloadError, match="participant_oi.*no data rows"):
            validate_payload(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, text.encode())


def test_header_only_new_cash_file_is_not_accepted_as_fno():
    body = make_zip("BhavCopy_NSE_CM_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER + "\n")
    with pytest.raises(PayloadError, match="fno"):
        validate_payload(FileKind.FNO, FileFormat.NEW, body)


def test_new_format_first_row_too_short_to_read_the_segment_is_rejected():
    for kind, fmt, member, header in _ZIP_HEADERS_BY_CASE:
        if fmt is not FileFormat.NEW:
            continue
        for row in ("2024-06-28", "2024-06-28,2024-06-28", "garbage"):
            with pytest.raises(PayloadError, match=kind.value):
                validate_payload(kind, fmt, make_zip(member, header + "\n" + row + "\n"))
    # wrong segment still rejected
    with pytest.raises(PayloadError, match="segment"):
        validate_payload(
            FileKind.CASH,
            FileFormat.NEW,
            make_zip("BhavCopy_NSE_CM_0_0_0_20240628_F_0000.csv", _UDIFF_HEADER + "\n" + FNO_NEW_ROW + "\n"),
        )


def test_plain_csv_passed_to_a_zip_kind_is_rejected():
    plain = (_CASH_OLD_HEADER + "\nAAA,EQ,1\n").encode()
    for kind, fmt, _, _ in _ZIP_HEADERS_BY_CASE:
        with pytest.raises(PayloadError, match=kind.value):
            validate_payload(kind, fmt, plain)


def test_single_data_row_files_of_each_kind_still_pass():
    for kind, fmt, member, header in _ZIP_HEADERS_BY_CASE:
        row = {
            (FileKind.CASH, FileFormat.OLD): "AAA,EQ,1",
            (FileKind.FNO, FileFormat.OLD): "FUTSTK,A,1",
            (FileKind.CASH, FileFormat.NEW): CASH_NEW_ROW,
            (FileKind.FNO, FileFormat.NEW): FNO_NEW_ROW,
        }[(kind, fmt)]
        validate_payload(kind, fmt, make_zip(member, header + "\n" + row))  # no trailing newline
        validate_payload(kind, fmt, make_zip(member, header + "\r\n" + row + "\r\n", nl="\r\n"))
    validate_payload(FileKind.INDEX_CLOSE, FileFormat.PLAIN, (_INDEX_HEADER + "\nNifty 50,1").encode())
    validate_payload(
        FileKind.PARTICIPANT_OI,
        FileFormat.PLAIN,
        (_PARTICIPANT_TITLE + "\r\n" + _PARTICIPANT_HEADER + "\r\nCLIENT,1").encode(),
    )


# ---- the content date of the new cash and F&O files --------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "member", "row"),
    [
        (FileKind.CASH, "BhavCopy_NSE_CM_0_0_0_20240628_F_0000.csv", CASH_NEW_ROW),
        (FileKind.FNO, "BhavCopy_NSE_FO_0_0_0_20240628_F_0000.csv", FNO_NEW_ROW),
    ],
)
def test_a_new_format_file_dated_another_day_is_rejected(kind, member, row):
    body = make_zip(member, _UDIFF_HEADER + "\n" + row + "\n")  # TradDt 2024-06-28

    validate_payload(kind, FileFormat.NEW, body, day=DAY)
    with pytest.raises(PayloadError) as err:
        validate_payload(kind, FileFormat.NEW, body, day=date(2024, 7, 1))
    assert "2024-06-28" in str(err.value) and "2024-07-01" in str(err.value)


def test_save_file_checks_the_content_date_and_writes_nothing_on_a_mismatch(store: ArchiveStore, tmp_path: Path):
    body = make_zip("BhavCopy_NSE_CM_0_0_0_20240701_F_0000.csv", _UDIFF_HEADER + "\n" + CASH_NEW_ROW + "\n")

    with pytest.raises(PayloadError):
        store.save_file(FileKind.CASH, FileFormat.NEW, date(2024, 7, 1), body)
    assert not [p for p in (tmp_path / "archive").rglob("*") if p.is_file()]


def test_the_old_format_content_date_is_not_checked():
    """No real old-format data row is pinned in the repo, so its TIMESTAMP format is not guessed."""
    body = make_zip("cm28JUN2024bhav.csv", _CASH_OLD_HEADER + "\nAAA,EQ,1\n")
    validate_payload(FileKind.CASH, FileFormat.OLD, body, day=date(2024, 7, 1))
