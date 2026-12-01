"""Parsers for the two small NSE files (participant open interest, index close) and their event-store items.

Fixtures are synthetic but copy the real layout observed on 2024-06-28: a title row with doubled quotes, a header
row with literal TAB characters inside some column names, CRLF line endings in the participant file, and `-`
placeholders in the VIX row of the index-close file.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from harness.sensors import nse_parse
from harness.sensors.nse_catalog import FileKind, event_time_for
from harness.sensors.nse_parse import (
    ParseError,
    parse_index_close,
    parse_participant_oi,
    register_parsed,
)
from harness.sensors.nse_register import RegisteredFile
from harness.store import EventStore, make_session_factory

TITLE = '""Participant wise Open Interest (no. of contracts) in Equity Derivatives as on Jun 03,2024"",,,,,,,,,,,,,,'
HEADER = (
    "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\t,"
    "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short,"
    "Option Stock Call Long,Option Stock Put Long,Option Stock Call Short,Option Stock Put Short,"
    "Total Long Contracts\t,Total Short Contracts"
)
# Each participant: 14 values in header order. The TOTAL row is the column sums.
PARTICIPANTS = {
    "Client": [100, 90, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 500, 400],
    "DII": [20, 10, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 50, 40],
    "FII": [30, 60, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 70, 80],
    "Pro": [50, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 60, 100],
}


def _participant_text(newline: str = "\r\n", *, title: str = TITLE, header: str = HEADER, rows=None) -> str:
    if rows is None:
        rows = {name: list(vals) for name, vals in PARTICIPANTS.items()}
        rows["TOTAL"] = [sum(col) for col in zip(*PARTICIPANTS.values())]
    lines = [title, header] + [f"{name}," + ",".join(str(v) for v in vals) for name, vals in rows.items()]
    return newline.join(lines) + newline


def _participant(newline: str = "\r\n", **kwargs) -> bytes:
    return _participant_text(newline, **kwargs).encode("utf-8")


INDEX_HEADER = (
    "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,"
    "Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield"
)
INDEX_ROWS = [
    "Nifty 50,28-06-2024,24085.9,24174,23985.8,24010.6,-33.9,-.14,354779832,41242.87,22.85,4.14,1.25",
    "Nifty Next 50,28-06-2024,71536.05,71829,71365.15,71523.45,182.8,.26,453449939,16587.95,25.63,5,1.06",
    "India VIX,28-06-2024,13.5,14.2,13.1,13.77,-0.1,-.72,-,-,-,-,-",
    "Nifty50 USD,28-06-2024,-,-,-,9977.13,-5.54,-.06,-,-,-,-,-",
]


def _index_text(newline: str = "\n", rows=None) -> str:
    return newline.join([INDEX_HEADER] + (INDEX_ROWS if rows is None else rows)) + newline


def _index(newline: str = "\n", rows=None) -> bytes:
    return _index_text(newline, rows).encode("utf-8")


# ---- participant open interest -----------------------------------------------------------------------------------


def test_participant_oi_values_and_date():
    parsed = parse_participant_oi(_participant(), filename="fao_participant_oi_03062024.csv")

    assert parsed["trading_date"] == "2024-06-03"
    assert set(parsed["participants"]) == {"Client", "DII", "FII", "Pro", "TOTAL"}
    fii = parsed["participants"]["FII"]
    assert fii["future_index_long"] == 30
    assert fii["future_index_short"] == 60
    assert fii["option_index_put_short"] == 36
    assert fii["total_long_contracts"] == 70
    assert fii["total_short_contracts"] == 80
    assert all(isinstance(v, int) for row in parsed["participants"].values() for v in row.values())
    assert len(fii) == 14

    # The TOTAL row is the sum of the four participant rows, column by column.
    total = parsed["participants"]["TOTAL"]
    for column in total:
        assert total[column] == sum(parsed["participants"][p][column] for p in ("Client", "DII", "FII", "Pro"))
    assert total["future_index_long"] == total["future_index_short"] == 200


def test_participant_oi_column_names_are_snake_case():
    fii = parse_participant_oi(_participant(), filename="f.csv")["participants"]["FII"]
    assert list(fii) == [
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
    ]


def test_participant_oi_strips_header_whitespace_and_tab():
    # The real header carries TABs inside "Future Stock Short" and "Total Long Contracts"; trailing spaces too.
    header = HEADER.replace("Total Short Contracts", "Total Short Contracts  ").replace("Client Type", " Client Type")
    parsed = parse_participant_oi(_participant(header=header), filename="f.csv")
    fii = parsed["participants"]["FII"]
    assert fii["future_stock_short"] == 32
    assert fii["total_long_contracts"] == 70
    assert fii["total_short_contracts"] == 80
    assert not any("\t" in column or column != column.strip() for column in fii)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_crlf_and_utf8_bom_are_tolerated(newline):
    plain = parse_participant_oi(_participant(newline), filename="f.csv")
    with_bom = parse_participant_oi(b"\xef\xbb\xbf" + _participant(newline), filename="f.csv")
    assert with_bom == plain

    index_plain = parse_index_close(_index(newline), filename="g.csv")
    index_bom = parse_index_close(b"\xef\xbb\xbf" + _index(newline), filename="g.csv")
    assert index_bom == index_plain
    assert index_plain["trading_date"] == "2024-06-28"
    assert "Nifty 50" in index_plain["indices"]


def test_participant_oi_tolerates_a_missing_final_newline_and_blank_lines():
    text = _participant_text("\n").rstrip("\n") + "\n\n\n"
    assert parse_participant_oi(text.encode(), filename="f.csv")["trading_date"] == "2024-06-03"


# ---- index close -------------------------------------------------------------------------------------------------


def test_index_close_values_and_vix_row_with_dashes_as_none():
    parsed = parse_index_close(_index(), filename="ind_close_all_28062024.csv")

    assert parsed["trading_date"] == "2024-06-28"
    assert set(parsed["indices"]) == {"Nifty 50", "Nifty Next 50", "India VIX", "Nifty50 USD"}
    nifty = parsed["indices"]["Nifty 50"]
    assert nifty == {
        "open": 24085.9,
        "high": 24174.0,
        "low": 23985.8,
        "close": 24010.6,
        "points_change": -33.9,
        "pct_change": -0.14,
        "volume": 354779832.0,
        "turnover_cr": 41242.87,
        "pe": 22.85,
        "pb": 4.14,
        "div_yield": 1.25,
    }
    assert all(isinstance(v, float) for v in nifty.values())
    assert parsed["indices"]["Nifty Next 50"]["pct_change"] == 0.26  # leading-dot number ".26"

    vix = parsed["indices"]["India VIX"]
    assert vix["close"] == 13.77
    for column in ("volume", "turnover_cr", "pe", "pb", "div_yield"):
        assert vix[column] is None
    # Open/high/low may be dashes too (rate and USD indices).
    usd = parsed["indices"]["Nifty50 USD"]
    assert usd["open"] is None and usd["high"] is None and usd["low"] is None
    assert usd["close"] == 9977.13


def test_index_close_blank_cells_are_none():
    parsed = parse_index_close(
        _index(rows=["Nifty 50,28-06-2024,1,2,0.5,1.5,0.1,0.2,,,,,"]), filename="g.csv"
    )
    assert parsed["indices"]["Nifty 50"]["volume"] is None
    assert parsed["indices"]["Nifty 50"]["div_yield"] is None


# ---- failures ----------------------------------------------------------------------------------------------------


def test_an_unexpected_header_raises_parse_error_naming_file_and_header():
    body = _participant(header=HEADER.replace("Future Index Long", "Futures Idx Long"))
    with pytest.raises(ParseError) as caught:
        parse_participant_oi(body, filename="fao_participant_oi_03062024.csv")
    assert "fao_participant_oi_03062024.csv" in str(caught.value)
    assert "Futures Idx Long" in str(caught.value)

    bad_index = INDEX_HEADER.replace("Closing Index Value", "Close")
    with pytest.raises(ParseError) as caught:
        parse_index_close((bad_index + "\n" + INDEX_ROWS[0] + "\n").encode(), filename="ind_close_all_28062024.csv")
    assert "ind_close_all_28062024.csv" in str(caught.value)
    assert "Close" in str(caught.value)


def test_a_missing_title_or_date_raises_parse_error():
    with pytest.raises(ParseError, match="f.csv"):
        parse_participant_oi(_participant(title='""Something else entirely"",,,'), filename="f.csv")
    with pytest.raises(ParseError, match="f.csv"):
        parse_participant_oi(_participant(title=TITLE.replace("Jun 03,2024", "Foo 03,2024")), filename="f.csv")


@pytest.mark.parametrize("bad", ["12x", "1.5", "", "-", "nan", "1_000", "1e3"])
def test_a_participant_row_with_a_non_numeric_value_raises_parse_error(bad):
    rows = {name: list(vals) for name, vals in PARTICIPANTS.items()}
    rows["TOTAL"] = [sum(col) for col in zip(*PARTICIPANTS.values())]
    rows["FII"][1] = bad
    with pytest.raises(ParseError) as caught:
        parse_participant_oi(_participant(rows=rows), filename="f.csv")
    assert "f.csv" in str(caught.value) and "FII" in str(caught.value)


@pytest.mark.parametrize("bad", ["abc", "nan", "inf", "1_0", "1e5"])
def test_an_index_row_with_a_non_numeric_value_raises_parse_error(bad):
    row = f"Nifty 50,28-06-2024,{bad},24174,23985.8,24010.6,-33.9,-.14,1,1,22.85,4.14,1.25"
    with pytest.raises(ParseError) as caught:
        parse_index_close(_index(rows=[row]), filename="g.csv")
    assert "g.csv" in str(caught.value) and "Nifty 50" in str(caught.value)


def test_participant_oi_requires_exactly_the_five_rows():
    rows = {name: list(vals) for name, vals in PARTICIPANTS.items()}  # no TOTAL
    with pytest.raises(ParseError, match="TOTAL"):
        parse_participant_oi(_participant(rows=rows), filename="f.csv")
    rows["TOTAL"] = [sum(col) for col in zip(*PARTICIPANTS.values())]
    rows["Martian"] = [1] * 14
    with pytest.raises(ParseError, match="Martian"):
        parse_participant_oi(_participant(rows=rows), filename="f.csv")


def test_participant_oi_row_with_the_wrong_number_of_cells_raises():
    text = _participant_text("\n").replace("DII,20,10,", "DII,20,", 1)
    with pytest.raises(ParseError, match="DII"):
        parse_participant_oi(text.encode(), filename="f.csv")


def test_index_close_rejects_mixed_dates_bad_dates_and_empty_data():
    mixed = [INDEX_ROWS[0], INDEX_ROWS[1].replace("28-06-2024", "27-06-2024")]
    with pytest.raises(ParseError, match="date"):
        parse_index_close(_index(rows=mixed), filename="g.csv")
    with pytest.raises(ParseError, match="date"):
        parse_index_close(_index(rows=[INDEX_ROWS[0].replace("28-06-2024", "2024-06-28")]), filename="g.csv")
    with pytest.raises(ParseError, match="no data rows"):
        parse_index_close(_index(rows=[]), filename="g.csv")


def test_undecodable_and_empty_bodies_raise_parse_error():
    with pytest.raises(ParseError, match="f.csv"):
        parse_participant_oi(b"\xff\xfe\x00bad", filename="f.csv")
    with pytest.raises(ParseError, match="g.csv"):
        parse_index_close(b"", filename="g.csv")
    with pytest.raises(ParseError, match="f.csv"):
        parse_participant_oi(b"", filename="f.csv")


def test_parse_error_is_a_value_error():
    assert issubclass(ParseError, ValueError)


def test_parsers_never_read_wall_time():
    source = Path(nse_parse.__file__).read_text(encoding="utf-8")
    assert "now(" not in source
    assert "time.time" not in source
    assert "today(" not in source
    for forbidden in ("deepagents", "langchain", "spike"):
        assert forbidden not in source


# ---- event-store items -------------------------------------------------------------------------------------------


DAY = date(2024, 6, 3)
FILE_KEY = f"participant_oi|plain|{DAY:%Y-%m-%d}|0123456789abcdef"
AVAILABLE = datetime(2024, 6, 4, 2, 30, tzinfo=timezone.utc)


@pytest.fixture()
def events() -> EventStore:
    return EventStore(make_session_factory("sqlite://"))


def _registered(key: str = FILE_KEY, available: datetime = AVAILABLE) -> RegisteredFile:
    return RegisteredFile(key=key, available_time=available, availability="assumed", added=True)


def test_register_parsed_copies_times_and_links_the_file_key(events):
    parsed = parse_participant_oi(_participant(), filename="f.csv")

    assert register_parsed(events, _registered(), FileKind.PARTICIPANT_OI, parsed, day=DAY) is True

    item = events.latest("participant_oi", AVAILABLE)
    assert item is not None
    assert item.key == "2024-06-03|0123456789abcdef"
    assert item.event_time == event_time_for(DAY)
    assert item.available_time == AVAILABLE
    assert item.source == "nse_archive"
    assert item.payload == {**parsed, "file_key": FILE_KEY}
    assert item.payload["file_key"] == FILE_KEY


def test_register_parsed_is_idempotent_and_revisions_get_their_own_item(events):
    parsed = parse_participant_oi(_participant(), filename="f.csv")
    assert register_parsed(events, _registered(), FileKind.PARTICIPANT_OI, parsed, day=DAY) is True
    assert register_parsed(events, _registered(), FileKind.PARTICIPANT_OI, parsed, day=DAY) is False

    revised_key = f"participant_oi|plain|{DAY:%Y-%m-%d}|fedcba9876543210"
    later = datetime(2024, 6, 6, 9, 0, tzinfo=timezone.utc)
    assert register_parsed(events, _registered(revised_key, later), FileKind.PARTICIPANT_OI, parsed, day=DAY)
    assert events.count("participant_oi") == 2
    # A replay clock before the revision sees only the original.
    assert events.latest("participant_oi", AVAILABLE).key == "2024-06-03|0123456789abcdef"


def test_register_parsed_index_close_uses_its_own_item_kind(events):
    day = date(2024, 6, 28)
    key = f"index_close|plain|{day:%Y-%m-%d}|aaaaaaaaaaaaaaaa"
    parsed = parse_index_close(_index(), filename="g.csv")
    assert register_parsed(events, _registered(key), FileKind.INDEX_CLOSE, parsed, day=day)
    item = events.latest("index_close", AVAILABLE)
    assert item.key == "2024-06-28|aaaaaaaaaaaaaaaa"
    assert item.payload["indices"]["India VIX"]["volume"] is None
    assert events.count("participant_oi") == 0


def test_register_parsed_refuses_the_wrong_kind_or_a_day_that_disagrees(events):
    parsed = parse_participant_oi(_participant(), filename="f.csv")
    with pytest.raises(ValueError):
        register_parsed(events, _registered(), FileKind.CASH, parsed, day=DAY)
    with pytest.raises(ValueError, match="index_close"):
        register_parsed(events, _registered(), FileKind.INDEX_CLOSE, parsed, day=DAY)  # key says participant_oi
    with pytest.raises(ParseError, match="2024-06-03"):
        register_parsed(events, _registered(), FileKind.PARTICIPANT_OI, parsed, day=date(2024, 6, 4))
    assert events.count() == 0


# ---- review round 1 ----------------------------------------------------------------------------------------------


def test_an_identical_duplicate_index_row_is_kept_once_with_the_first_values():
    parsed = parse_index_close(_index(rows=[INDEX_ROWS[0], INDEX_ROWS[1], INDEX_ROWS[0]]), filename="g.csv")
    assert list(parsed["indices"]) == ["Nifty 50", "Nifty Next 50"]
    assert parsed["indices"]["Nifty 50"]["close"] == 24010.6


def test_a_differing_duplicate_index_row_raises_naming_file_index_and_both_rows():
    other = INDEX_ROWS[0].replace("24010.6", "24999.9")
    with pytest.raises(ParseError) as caught:
        parse_index_close(_index(rows=[INDEX_ROWS[0], other]), filename="ind_close_all_28062024.csv")
    message = str(caught.value)
    assert "ind_close_all_28062024.csv" in message
    assert "Nifty 50" in message
    assert "24010.6" in message and "24999.9" in message


def test_a_participant_file_with_a_title_and_a_commas_only_line_raises_parse_error():
    body = (TITLE + "\r\n,,,,,,,,,,,,,,\r\n").encode()
    with pytest.raises(ParseError, match="f.csv.*no header row"):
        parse_participant_oi(body, filename="f.csv")


@pytest.mark.parametrize("body", [b"\n\n  \n", b",,,,,\n", b"\xef\xbb\xbf\r\n"])
def test_an_index_file_with_no_header_row_raises_parse_error(body):
    with pytest.raises(ParseError, match="g.csv.*no header row"):
        parse_index_close(body, filename="g.csv")


def test_an_index_value_too_large_for_a_float_raises_parse_error():
    row = f"Nifty 50,28-06-2024,{'1' * 400},24174,23985.8,24010.6,-33.9,-.14,1,1,22.85,4.14,1.25"
    with pytest.raises(ParseError) as caught:
        parse_index_close(_index(rows=[row]), filename="g.csv")
    message = str(caught.value)
    assert "g.csv" in message and "Nifty 50" in message and "open" in message


def test_non_ascii_digits_are_rejected():
    arabic = "١٢٣"  # Arabic-Indic 123
    row = f"Nifty 50,28-06-2024,{arabic},24174,23985.8,24010.6,-33.9,-.14,1,1,22.85,4.14,1.25"
    with pytest.raises(ParseError, match="Nifty 50"):
        parse_index_close(_index(rows=[row]), filename="g.csv")

    rows = {name: list(vals) for name, vals in PARTICIPANTS.items()}
    rows["TOTAL"] = [sum(col) for col in zip(*PARTICIPANTS.values())]
    rows["FII"][1] = arabic
    with pytest.raises(ParseError, match="FII"):
        parse_participant_oi(_participant(rows=rows), filename="f.csv")


def test_a_participant_integer_too_large_for_int_raises_parse_error():
    rows = {name: list(vals) for name, vals in PARTICIPANTS.items()}
    rows["TOTAL"] = [sum(col) for col in zip(*PARTICIPANTS.values())]
    rows["FII"][1] = "9" * 5000
    with pytest.raises(ParseError) as caught:
        parse_participant_oi(_participant(rows=rows), filename="f.csv")
    assert "f.csv" in str(caught.value) and "FII" in str(caught.value)


def test_a_csv_field_over_the_reader_limit_raises_parse_error_naming_the_file():
    huge = '"' + "x" * 200_000 + '"'  # larger than csv's default field limit: the reader raises csv.Error
    with pytest.raises(ParseError) as err:
        parse_index_close(_index_text(rows=[huge + ",28-06-2024,1,1,1,1,1,1,1,1,1,1,1"]).encode("utf-8"), filename="big.csv")
    assert "big.csv" in str(err.value)
    with pytest.raises(ParseError) as err:
        parse_participant_oi(_participant_text(header=HEADER + "," + huge).encode("utf-8"), filename="big_oi.csv")
    assert "big_oi.csv" in str(err.value)
