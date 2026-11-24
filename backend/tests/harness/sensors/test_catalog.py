from datetime import date, datetime, timezone

from harness.sensors.nse_catalog import (
    FileFormat,
    FileKind,
    SMALL_KINDS,
    assumed_available_time,
    event_time_for,
    filename_for,
    formats_for,
    url_for,
    weekdays,
)


def test_old_cash_url_for_a_2022_date():
    assert url_for(FileKind.CASH, FileFormat.OLD, date(2022, 6, 1)) == (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/2022/JUN/cm01JUN2022bhav.csv.zip"
    )


def test_new_fno_url_for_a_2025_date():
    assert url_for(FileKind.FNO, FileFormat.NEW, date(2025, 1, 2)) == (
        "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20250102_F_0000.csv.zip"
    )


def test_participant_oi_and_index_close_urls():
    day = date(2024, 6, 3)
    assert url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, day) == (
        "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_03062024.csv"
    )
    assert url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, day) == (
        "https://nsearchives.nseindia.com/content/indices/ind_close_all_03062024.csv"
    )


def test_filename_is_last_url_segment():
    assert filename_for(FileKind.CASH, FileFormat.OLD, date(2022, 6, 1)) == "cm01JUN2022bhav.csv.zip"
    assert filename_for(FileKind.FNO, FileFormat.NEW, date(2025, 1, 2)) == "BhavCopy_NSE_FO_0_0_0_20250102_F_0000.csv.zip"
    assert filename_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, date(2024, 6, 3)) == "ind_close_all_03062024.csv"


def test_formats_across_the_july_2024_boundary():
    assert formats_for(FileKind.CASH, date(2024, 6, 27)) == (FileFormat.OLD,)
    assert formats_for(FileKind.FNO, date(2024, 6, 27)) == (FileFormat.OLD,)
    for kind in (FileKind.CASH, FileKind.FNO):
        assert formats_for(kind, date(2024, 6, 28)) == (FileFormat.NEW, FileFormat.OLD)
        assert formats_for(kind, date(2024, 7, 5)) == (FileFormat.NEW, FileFormat.OLD)
        assert formats_for(kind, date(2024, 7, 8)) == (FileFormat.NEW,)
    for kind in SMALL_KINDS:
        for day in (date(2019, 1, 2), date(2024, 6, 28), date(2026, 11, 20)):
            assert formats_for(kind, day) == (FileFormat.PLAIN,)


def test_event_time_is_1530_ist_as_utc():
    assert event_time_for(date(2024, 6, 4)) == datetime(2024, 6, 4, 10, 0, tzinfo=timezone.utc)


def test_assumed_bound_is_0800_ist_next_day():
    assert assumed_available_time(date(2024, 6, 4)) == datetime(2024, 6, 5, 2, 30, tzinfo=timezone.utc)
    # Friday -> Saturday
    assert assumed_available_time(date(2024, 6, 7)) == datetime(2024, 6, 8, 2, 30, tzinfo=timezone.utc)
    assert assumed_available_time(date(2024, 12, 31)) == datetime(2025, 1, 1, 2, 30, tzinfo=timezone.utc)


def test_weekdays_skip_weekends_and_include_both_ends():
    # Fri 2024-06-07 .. Tue 2024-06-11
    assert list(weekdays(date(2024, 6, 7), date(2024, 6, 11))) == [
        date(2024, 6, 7),
        date(2024, 6, 10),
        date(2024, 6, 11),
    ]
    assert list(weekdays(date(2024, 6, 8), date(2024, 6, 9))) == []


def test_old_fno_url_for_a_september_2019_date():
    day = date(2019, 9, 30)
    assert url_for(FileKind.FNO, FileFormat.OLD, day) == (
        "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2019/SEP/fo30SEP2019bhav.csv.zip"
    )
    assert filename_for(FileKind.FNO, FileFormat.OLD, day) == "fo30SEP2019bhav.csv.zip"


def test_new_cash_url_for_a_march_2025_date():
    day = date(2025, 3, 3)
    assert url_for(FileKind.CASH, FileFormat.NEW, day) == (
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20250303_F_0000.csv.zip"
    )
    assert filename_for(FileKind.CASH, FileFormat.NEW, day) == "BhavCopy_NSE_CM_0_0_0_20250303_F_0000.csv.zip"
