"""The NSE archive CLI against a scripted fake transport. No network, no wall clock, no real sleeping."""

from __future__ import annotations

import re
import subprocess
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from harness.sensors import nse_commands
from harness.sensors.nse_archive_store import ArchiveStore, DayState
from harness.sensors.nse_catalog import FileFormat, FileKind, formats_for, url_for
from harness.sensors.nse_commands import main
from harness.sensors.nse_fetch import Response
from harness.store import make_session_factory
from tests.harness.sensors.test_commands import revised_bytes
from tests.harness.sensors.test_nse_archive import ALL_KINDS, ScriptedTransport, ist, not_found

MON = date(2024, 7, 15)  # a Monday: the new format only
TUE = date(2024, 7, 16)
CLOCK_TIME = ist(2024, 7, 16, 7, 30)  # the morning after MON: its files are public, MON is inside the grace window
FLAG = "--accept-unreviewed-terms"
REAL_REQUEST_COMMANDS = [
    ["backfill", "--from", "2024-07-15"],
    ["daily"],
    ["verify", "--days", "2"],
    ["live-check", "--date", "2024-07-15"],
]


class SpyTransport:
    """A transport that fails the test if it is ever asked for anything."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url: str) -> Response:
        self.calls.append(url)
        raise AssertionError(f"unexpected request for {url}")


def never_sleep(seconds: float) -> None:
    return None


def run(argv: list[str], tmp_path: Path, transport, *, now: datetime = CLOCK_TIME, paths: bool = True) -> int:
    args = list(argv)
    if paths:
        args += ["--root", str(tmp_path / "root"), "--db", str(tmp_path / "db" / "store.db")]
    return main(args, transport=transport, clock=lambda: now, sleep=never_sleep)


def served(*days: date) -> ScriptedTransport:
    transport = ScriptedTransport()
    for day in days:
        transport.serve_ok(day)
    return transport


# ---- the flag ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", REAL_REQUEST_COMMANDS, ids=lambda c: c[0])
def test_real_request_commands_refuse_without_the_flag(command, tmp_path: Path, capsys):
    spy = SpyTransport()

    code = run(command, tmp_path, spy)

    out = capsys.readouterr().out
    assert code == 2
    assert spy.calls == []
    assert len(out.strip().splitlines()) == 1
    assert "unreviewed" in out and FLAG in out
    out.encode("ascii")
    assert not (tmp_path / "root").exists()  # nothing created: not the archive root, not the database directory
    assert not (tmp_path / "db").exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", REAL_REQUEST_COMMANDS, ids=lambda c: c[0])
def test_a_refused_command_builds_no_real_transport(command, tmp_path: Path, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a transport was built before the terms flag was checked")

    monkeypatch.setattr(nse_commands, "UrllibTransport", boom)

    code = run(command, tmp_path, None)

    assert code == 2
    assert list(tmp_path.iterdir()) == []


def test_status_runs_without_the_flag_and_makes_no_request(tmp_path: Path, capsys):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    capsys.readouterr()
    spy = SpyTransport()

    code = run(["status", "--from", "2024-07-15", "--to", "2024-07-16"], tmp_path, spy)

    out = capsys.readouterr().out
    assert code == 0
    assert spy.calls == []
    assert "complete=1" in out and "pending=1" in out  # MON fetched; TUE never asked
    assert "2024-07-16" in out  # the gap is listed
    out.encode("ascii")


def test_status_on_a_missing_archive_reports_never_run_and_creates_nothing(tmp_path: Path, capsys):
    code = run(["status"], tmp_path, SpyTransport())

    out = capsys.readouterr().out
    assert code == 0
    assert "never" in out.lower() or "no archive" in out.lower()
    assert list(tmp_path.iterdir()) == []


def test_status_with_the_default_paths_creates_nothing_in_the_cwd(tmp_path: Path, monkeypatch, capsys):
    root, db = tmp_path / "default_root", tmp_path / "default_db" / "store.db"
    monkeypatch.setattr(nse_commands, "default_paths", lambda: (root, db))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    code = main(["status"], transport=SpyTransport(), clock=lambda: CLOCK_TIME, sleep=never_sleep)

    assert code == 0
    assert list(elsewhere.iterdir()) == []
    assert not root.exists() and not db.parent.exists()


# ---- running ----------------------------------------------------------------------------------------------------


def test_backfill_with_the_flag_runs_against_a_fake_transport_and_exits_0(tmp_path: Path, capsys):
    transport = served(MON)

    code = run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, transport)

    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert code == 0
    out.encode("ascii")
    assert sorted(transport.calls) == sorted(
        url_for(kind, fmt, MON) for kind in ALL_KINDS for fmt in formats_for(kind, MON)
    )
    assert lines[0].startswith("2024-07-15") and "complete" in lines[0]  # one line per processed day
    assert "processed 1 day(s)" in lines[-1] and "complete=1" in lines[-1]  # then the summary
    assert (tmp_path / "root" / "cash" / "2024").is_dir()
    assert (tmp_path / "db" / "store.db").is_file()  # the parent directory of the database is created on demand


def test_rerunning_backfill_makes_no_requests(tmp_path: Path, capsys):
    argv = ["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG]
    assert run(argv, tmp_path, served(MON)) == 0
    capsys.readouterr()
    spy = SpyTransport()

    code = run(argv, tmp_path, spy)

    assert code == 0 and spy.calls == []
    assert "processed 0 day(s)" in capsys.readouterr().out


def test_to_defaults_to_today_and_today_comes_from_the_clock_in_ist(tmp_path: Path, capsys):
    # 20:00 UTC on Monday is 01:30 IST on Tuesday: today is Tuesday, not Monday
    transport = served(MON)
    for url in (url_for(kind, fmt, TUE) for kind in ALL_KINDS for fmt in formats_for(kind, TUE)):
        transport.serve(url, not_found())
    now = datetime(2024, 7, 15, 20, 0, tzinfo=timezone.utc)

    code = run(["backfill", "--from", "2024-07-15", FLAG], tmp_path, transport, now=now)

    out = capsys.readouterr().out
    assert code == 0
    assert "2024-07-15" in out and "2024-07-16" in out  # both days were processed, so today was Tuesday
    assert "processed 2 day(s)" in out
    assert "pending" in out.splitlines()[1]  # Tuesday's 404s are provisional inside the grace window


def test_to_today_is_accepted_explicitly(tmp_path: Path, capsys):
    transport = served(MON)
    for url in (url_for(kind, fmt, TUE) for kind in ALL_KINDS for fmt in formats_for(kind, TUE)):
        transport.serve(url, not_found())

    assert run(["backfill", "--from", "2024-07-15", "--to", "today", FLAG], tmp_path, transport) == 0
    assert "processed 2 day(s)" in capsys.readouterr().out


def test_daily_with_the_flag_catches_up_and_prints_a_line_per_day(tmp_path: Path, capsys):
    transport = served(MON)
    for url in (url_for(kind, fmt, TUE) for kind in ALL_KINDS for fmt in formats_for(kind, TUE)):
        transport.serve(url, not_found())

    code = run(["daily", "--lookback-days", "1", FLAG], tmp_path, transport)

    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert code == 0
    assert lines[0].startswith("2024-07-15") and "complete" in lines[0]
    assert lines[1].startswith("2024-07-16") and "pending" in lines[1]
    assert "processed 2 day(s)" in lines[-1]


def test_verify_with_the_flag_rechecks_held_files(tmp_path: Path, capsys):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    capsys.readouterr()
    transport = served(MON)

    code = run(["verify", "--days", "2", FLAG], tmp_path, transport)

    out = capsys.readouterr().out
    assert code == 0
    assert len(transport.calls) == 4  # the four held files, re-fetched
    assert "verified 4 file(s), 0 revision(s)" in out


def test_a_refusal_exits_3_and_prints_the_date_and_url(tmp_path: Path, capsys):
    transport = served(MON)
    refused = url_for(FileKind.PARTICIPANT_OI, FileFormat.PLAIN, MON)
    transport.serve(refused, Response(429, b""))

    code = run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, transport)

    out = capsys.readouterr().out
    assert code == 3
    assert "2024-07-15" in out and refused in out
    out.encode("ascii")


def test_a_refusal_during_verify_also_exits_3(tmp_path: Path, capsys):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    capsys.readouterr()
    transport = served(MON)
    refused = url_for(FileKind.CASH, FileFormat.NEW, MON)
    transport.serve(refused, Response(403, b""))

    code = run(["verify", "--days", "2", FLAG], tmp_path, transport)

    assert code == 3
    assert refused in capsys.readouterr().out


# ---- live-check -------------------------------------------------------------------------------------------------


def test_live_check_prints_a_line_per_kind_and_format_and_writes_nothing_under_the_default_root(
    tmp_path: Path, monkeypatch, capsys
):
    root, db = tmp_path / "default_root", tmp_path / "default_db" / "store.db"
    monkeypatch.setattr(nse_commands, "default_paths", lambda: (root, db))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    transport = served(MON)

    code = main(
        ["live-check", "--date", "2024-07-15", FLAG], transport=transport, clock=lambda: CLOCK_TIME, sleep=never_sleep
    )

    lines = capsys.readouterr().out.strip().splitlines()
    assert code == 0
    assert not root.exists() and not db.parent.exists()  # nothing under the default root or database location
    assert list(scratch.iterdir()) == []  # the temporary root and store are deleted afterwards
    assert len(lines) == 4  # cash new, fno new, participant OI, index close
    for line, (kind, fmt) in zip(lines, [(k, f) for k in ALL_KINDS for f in formats_for(k, MON)]):
        assert kind.value in line and fmt.value in line
        assert "ok" in line and "fetched" in line
        assert re.search(r"\b\d+ bytes\b", line) and re.search(r"sha256=[0-9a-f]{8}\b", line)
        line.encode("ascii")


def test_live_check_reports_a_missing_file_without_failing(tmp_path: Path, capsys):
    transport = ScriptedTransport()
    for kind in ALL_KINDS:
        for fmt in formats_for(kind, MON):
            transport.serve(url_for(kind, fmt, MON), not_found())

    code = run(["live-check", "--date", "2024-07-15", FLAG], tmp_path, transport)

    lines = capsys.readouterr().out.strip().splitlines()
    assert code == 0 and len(lines) == 4
    assert all("not_found" in line for line in lines)


def test_live_check_stops_on_a_refusal_with_exit_3(tmp_path: Path, capsys):
    transport = ScriptedTransport()
    refused = url_for(FileKind.CASH, FileFormat.NEW, MON)
    transport.serve(refused, Response(429, b""))

    code = run(["live-check", "--date", "2024-07-15", FLAG], tmp_path, transport)

    assert code == 3
    assert "2024-07-15" in capsys.readouterr().out


# ---- usage errors -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["backfill", "--from", "2024-13-45", FLAG],
        ["backfill", "--from", "15-07-2024", FLAG],
        ["backfill", "--from", "2024-07-15", "--to", "tomorrow", FLAG],
        ["backfill", FLAG],  # --from is required
        ["backfill", "--from", "2024-07-20", "--to", "2024-07-15", FLAG],  # start after end
        ["daily", "--lookback-days", "-1", FLAG],
        ["verify", FLAG],  # --days is required
        ["verify", "--days", "0", FLAG],
        ["verify", "--days", "many", FLAG],
        ["live-check", "--date", "yesterday", FLAG],
        ["live-check", "--date", "2024-07-30", FLAG],  # after today
        ["status", "--from", "not-a-date"],
        ["status", "--from", "2024-07-20", "--to", "2024-07-15"],
        ["nonsense"],
        [],
    ],
    ids=lambda a: " ".join(a) or "no-command",
)
def test_bad_input_exits_2_and_creates_nothing(argv, tmp_path: Path):
    spy = SpyTransport()

    assert run(argv, tmp_path, spy) == 2
    assert spy.calls == []
    assert list(tmp_path.iterdir()) == []


def test_an_archive_root_that_is_a_file_exits_2(tmp_path: Path, capsys):
    blocker = tmp_path / "root"
    blocker.write_text("not a directory")
    spy = SpyTransport()

    code = run(["backfill", "--from", "2024-07-15", FLAG], tmp_path, spy)

    assert code == 2 and spy.calls == []
    assert "root" in capsys.readouterr().out.lower()


def test_a_database_that_is_not_sqlite_exits_2(tmp_path: Path, capsys):
    db = tmp_path / "db" / "store.db"
    db.parent.mkdir()
    db.write_bytes(b"this is not a sqlite database" * 100)
    spy = SpyTransport()

    code = run(["backfill", "--from", "2024-07-15", FLAG], tmp_path, spy)

    assert code == 2 and spy.calls == []
    assert capsys.readouterr().out.strip()


# ---- storage errors ---------------------------------------------------------------------------------------------


def assert_one_error_line(capsys) -> str:
    """Exactly one plain error line on stdout, and no traceback anywhere."""
    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1, captured.out
    assert lines[0].startswith("error: ") and "rerun to resume" in lines[0]
    lines[0].encode("ascii")
    assert "Traceback" not in captured.out and captured.err == ""
    return lines[0]


def manifest_states(tmp_path: Path) -> dict[tuple[str, str], DayState]:
    store = ArchiveStore(tmp_path / "root", make_session_factory("sqlite:///" + (tmp_path / "db" / "store.db").as_posix()))
    return {(r.kind.value, r.fmt.value): r.state for r in store.rows(MON, MON)}


@pytest.mark.parametrize(
    ("blocked_kind", "expected_held"),
    [("cash", {}), ("fno", {("cash", "new"): DayState.FETCHED})],
    ids=["first-file", "after-a-file-was-fetched"],
)
def test_an_unwritable_archive_path_mid_run_exits_2_with_one_line(blocked_kind, expected_held, tmp_path: Path, capsys):
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / blocked_kind).write_text("a regular file where a directory should be")

    code = run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON))

    assert code == 2
    assert_one_error_line(capsys)
    assert manifest_states(tmp_path) == expected_held  # what was fetched before the failure is still recorded


@pytest.fixture
def locked_database(monkeypatch):
    def save_file(self, kind, fmt, day, body):
        raise OperationalError("INSERT INTO nse_manifest ...", {}, Exception("database is locked"))

    monkeypatch.setattr(ArchiveStore, "save_file", save_file)


def test_a_database_error_during_backfill_exits_2_with_one_line(locked_database, tmp_path: Path, capsys):
    code = run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON))

    assert code == 2
    assert "locked" in assert_one_error_line(capsys)


def test_a_database_error_during_verify_exits_2_with_one_line(tmp_path: Path, monkeypatch, capsys):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    capsys.readouterr()
    transport = served(MON)
    index = url_for(FileKind.INDEX_CLOSE, FileFormat.PLAIN, MON)
    transport.serve(index, Response(200, revised_bytes(FileKind.INDEX_CLOSE, FileFormat.PLAIN, MON)))  # changed bytes
    # verify records a revision with save_file: make that fail the way a locked database would
    def save_file(self, kind, fmt, day, body):
        raise OperationalError("INSERT INTO nse_manifest ...", {}, Exception("database is locked"))

    monkeypatch.setattr(ArchiveStore, "save_file", save_file)

    code = run(["verify", "--days", "2", FLAG], tmp_path, transport)

    assert code == 2
    assert "locked" in assert_one_error_line(capsys)
    assert set(manifest_states(tmp_path).values()) == {DayState.FETCHED}  # the held files are untouched


def test_a_database_error_during_live_check_exits_2_with_one_line(locked_database, tmp_path: Path, capsys):
    code = run(["live-check", "--date", "2024-07-15", FLAG], tmp_path, served(MON))

    assert code == 2
    assert "locked" in assert_one_error_line(capsys)


# ---- defaults and the data directory ----------------------------------------------------------------------------


def test_default_paths_are_independent_of_the_cwd(tmp_path: Path, monkeypatch, real_default_paths):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    backend = Path(nse_commands.__file__).resolve().parents[2]

    monkeypatch.chdir(first)
    from_first = real_default_paths()
    monkeypatch.chdir(second)
    from_second = real_default_paths()

    assert from_first == from_second
    root, db = from_first
    assert root.is_absolute() and db.is_absolute()
    assert root == backend / "data" / "nse_archive"
    assert db == backend / "data" / "harness_store.db"
    assert backend.name == "backend" and (backend / "harness").is_dir()


# ---- no test touches the real data root -------------------------------------------------------------------------

REAL_DATA_DIR = Path(nse_commands.__file__).resolve().parents[2] / "data"


def _inside_real_data(path: Path) -> bool:
    resolved = Path(path).resolve()
    return resolved == REAL_DATA_DIR or REAL_DATA_DIR in resolved.parents


def test_the_default_paths_a_test_sees_are_outside_the_real_data_root():
    root, db = nse_commands.default_paths()

    assert not _inside_real_data(root) and not _inside_real_data(db)


def test_the_guard_stops_a_lock_or_store_on_the_real_data_root_before_anything_happens(data_root_guard):
    with pytest.raises(AssertionError, match="real data root"):
        nse_commands._run_lock(REAL_DATA_DIR / "nse_archive", lambda: CLOCK_TIME)
    with pytest.raises(AssertionError, match="real data root"):
        nse_commands._open(
            REAL_DATA_DIR / "nse_archive", REAL_DATA_DIR / "harness_store.db", SpyTransport(), lambda: CLOCK_TIME,
            never_sleep,
        )

    assert len(data_root_guard.reached) == 2  # each attempt is recorded, so a swallowed error still fails teardown
    data_root_guard.reached.clear()  # this test reached it on purpose, through the guard only


def test_live_check_and_a_bad_live_check_date_stay_off_the_real_data_root(data_root_guard, capsys):
    transport = served(MON)

    assert main(["live-check", "--date", "2024-07-15", FLAG], transport=transport, clock=lambda: CLOCK_TIME,
                sleep=never_sleep) == 0
    assert main(["live-check", "--date", "2024-07-30", FLAG], transport=SpyTransport(), clock=lambda: CLOCK_TIME,
                sleep=never_sleep) == 2
    assert data_root_guard.reached == []


def test_main_uses_the_package_relative_defaults_whatever_the_cwd(tmp_path: Path, monkeypatch, capsys):
    root, db = tmp_path / "default_root", tmp_path / "default_db" / "store.db"
    monkeypatch.setattr(nse_commands, "default_paths", lambda: (root, db))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    code = main(
        ["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG],
        transport=served(MON),
        clock=lambda: CLOCK_TIME,
        sleep=never_sleep,
    )

    assert code == 0
    assert (root / "cash" / "2024").is_dir() and db.is_file()
    assert list(elsewhere.iterdir()) == []


def test_the_data_directory_ignores_everything_except_its_own_gitignore():
    # read from git's index, not from backend/data/: no test reads anything under the real data root
    repo = Path(nse_commands.__file__).resolve().parents[3]
    try:
        shown = subprocess.run(
            ["git", "-C", str(repo), "show", ":backend/data/.gitignore"], capture_output=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("git is not available")
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.decode("utf-8").splitlines() == ["*", "!.gitignore"]


# ---- circuit breakers and their options --------------------------------------------------------------------------

JULY = [date(2024, 7, d) for d in (1, 2, 3, 4, 5)]  # five weekdays, past the grace window on 2024-07-16
LATE_CLOCK = ist(2024, 7, 16, 20, 0)


def all_404(*days: date) -> ScriptedTransport:
    transport = ScriptedTransport()
    for day in days:
        for kind in ALL_KINDS:
            for fmt in formats_for(kind, day):
                transport.serve(url_for(kind, fmt, day), not_found())
    return transport


def test_a_blanket_404_stops_the_run_with_exit_3(tmp_path: Path, capsys):
    code = run(["backfill", "--from", "2024-07-01", "--to", "2024-07-05", FLAG], tmp_path, all_404(*JULY), now=LATE_CLOCK)

    out = capsys.readouterr().out
    assert code == 3
    assert "no_session" in out and "--max-no-session-streak" in out
    out.encode("ascii")


def test_max_no_session_streak_allows_a_long_closure(tmp_path: Path, capsys):
    argv = ["backfill", "--from", "2024-07-01", "--to", "2024-07-05", "--max-no-session-streak", "5", FLAG]

    assert run(argv, tmp_path, all_404(*JULY), now=LATE_CLOCK) == 0
    assert "no_session=5" in capsys.readouterr().out


def test_daily_stops_on_a_blanket_404_with_exit_3_and_accepts_a_longer_streak(tmp_path: Path, capsys):
    days = [date(2024, 7, d) for d in (1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 15, 16)]  # 07-15 and 07-16: inside the window
    argv = ["daily", "--lookback-days", "15", FLAG]

    assert run(argv, tmp_path / "default", all_404(*days), now=LATE_CLOCK) == 3
    assert "--max-no-session-streak" in capsys.readouterr().out
    assert run(argv + ["--max-no-session-streak", "10"], tmp_path / "raised", all_404(*days), now=LATE_CLOCK) == 0
    assert "no_session=10" in capsys.readouterr().out


def test_recheck_no_session_and_retry_failed_are_accepted(tmp_path: Path, capsys):
    argv = ["backfill", "--from", "2024-07-01", "--to", "2024-07-01", "--max-no-session-streak", "5", FLAG]
    assert run(argv, tmp_path, all_404(JULY[0]), now=LATE_CLOCK) == 0
    spy = SpyTransport()
    assert run(argv, tmp_path, spy, now=LATE_CLOCK) == 0 and spy.calls == []  # a holiday is not asked again
    capsys.readouterr()

    transport = all_404(JULY[0])
    assert run(argv + ["--recheck-no-session"], tmp_path, transport, now=LATE_CLOCK) == 0
    assert transport.calls  # asked again
    assert run(["daily", "--lookback-days", "0", "--retry-failed", FLAG], tmp_path, served(TUE)) == 0


def test_ten_failed_files_in_a_row_exit_3_with_one_stop_line(tmp_path: Path, capsys):
    transport = ScriptedTransport()
    for day in JULY:
        for kind in ALL_KINDS:
            for fmt in formats_for(kind, day):
                transport.serve(url_for(kind, fmt, day), Response(503, b""))

    code = run(["backfill", "--from", "2024-07-01", "--to", "2024-07-05", FLAG], tmp_path, transport, now=LATE_CLOCK)

    lines = capsys.readouterr().out.strip().splitlines()
    assert code == 3
    assert [line for line in lines if line.startswith("stopped:")] == [lines[-2]]
    assert "10 files in a row" in lines[-2]


@pytest.mark.parametrize("command", [["backfill", "--from", "2024-07-15"], ["daily"]], ids=lambda c: c[0])
@pytest.mark.parametrize("value", ["0", "-1", "many"])
def test_a_bad_max_no_session_streak_exits_2(value, command, tmp_path: Path):
    argv = command + ["--max-no-session-streak", value, FLAG]
    assert run(argv, tmp_path, SpyTransport()) == 2
    assert list(tmp_path.iterdir()) == []


# ---- one run at a time -------------------------------------------------------------------------------------------

LOCK_NAME = "nse_archive.lock"


class LockSpy(ScriptedTransport):
    """Records whether the lock file existed during each request; can raise on a chosen request."""

    def __init__(self, lock: Path, raise_on_call: BaseException | None = None) -> None:
        super().__init__()
        self.lock = lock
        self.seen_lock: list[bool] = []
        self.raise_on_call = raise_on_call

    def get(self, url: str) -> Response:
        self.seen_lock.append(self.lock.is_file())
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return super().get(url)


def lock_spy(tmp_path: Path, **kwargs) -> LockSpy:
    spy = LockSpy(tmp_path / "root" / LOCK_NAME, **kwargs)
    spy.serve_ok(MON)
    return spy


@pytest.mark.parametrize(
    "argv",
    [["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], ["daily", "--lookback-days", "1", FLAG]],
    ids=["backfill", "daily"],
)
def test_the_lock_is_held_during_the_run_and_removed_after_it(argv, tmp_path: Path):
    spy = lock_spy(tmp_path)
    for kind in ALL_KINDS:
        for fmt in formats_for(kind, TUE):
            spy.serve(url_for(kind, fmt, TUE), not_found())

    assert run(argv, tmp_path, spy) == 0

    assert spy.seen_lock and all(spy.seen_lock)
    assert not (tmp_path / "root" / LOCK_NAME).exists()


def test_verify_holds_the_lock(tmp_path: Path):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    spy = lock_spy(tmp_path)

    assert run(["verify", "--days", "2", FLAG], tmp_path, spy) == 0
    assert spy.seen_lock and all(spy.seen_lock)
    assert not (tmp_path / "root" / LOCK_NAME).exists()


@pytest.mark.parametrize(
    ("error", "code"),
    [(KeyboardInterrupt(), 130), (None, 3)],
    ids=["ctrl-c", "refusal"],
)
def test_the_lock_is_removed_after_ctrl_c_and_after_a_refusal(error, code, tmp_path: Path):
    spy = lock_spy(tmp_path, raise_on_call=error)
    if error is None:
        spy.serve(url_for(FileKind.CASH, FileFormat.NEW, MON), Response(429, b""))

    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, spy) == code
    assert spy.seen_lock and all(spy.seen_lock)
    assert not (tmp_path / "root" / LOCK_NAME).exists()


def test_a_second_run_exits_2_naming_the_lock_and_its_pid_and_leaves_it_alone(tmp_path: Path, capsys):
    lock = tmp_path / "root" / LOCK_NAME
    lock.parent.mkdir()
    lock.write_text("pid 4242\n", encoding="ascii")
    spy = SpyTransport()

    code = run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, spy)

    out = capsys.readouterr().out
    assert code == 2 and spy.calls == []
    assert str(lock) in out and "4242" in out and "only if no run is active" in out
    assert len(out.strip().splitlines()) == 1
    assert lock.read_text(encoding="ascii") == "pid 4242\n"  # another run's lock is never removed
    assert not (tmp_path / "db").exists()


def test_status_takes_no_lock_and_runs_while_one_is_held(tmp_path: Path, capsys):
    assert run(["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG], tmp_path, served(MON)) == 0
    lock = tmp_path / "root" / LOCK_NAME
    lock.write_text("pid 4242\n", encoding="ascii")
    capsys.readouterr()

    assert run(["status", "--from", "2024-07-15", "--to", "2024-07-15"], tmp_path, SpyTransport()) == 0
    assert "complete=1" in capsys.readouterr().out
    assert lock.read_text(encoding="ascii") == "pid 4242\n"


def test_live_check_locks_the_default_root(tmp_path: Path, monkeypatch):
    root, db = tmp_path / "default_root", tmp_path / "default_db" / "store.db"
    monkeypatch.setattr(nse_commands, "default_paths", lambda: (root, db))
    spy = LockSpy(root / LOCK_NAME)
    spy.serve_ok(MON)

    code = main(["live-check", "--date", "2024-07-15", FLAG], transport=spy, clock=lambda: CLOCK_TIME, sleep=never_sleep)

    assert code == 0
    assert spy.seen_lock and all(spy.seen_lock)
    assert not root.exists()  # the lock and the directory it needed are gone again


def test_live_check_exits_2_while_a_run_holds_the_default_root(tmp_path: Path, monkeypatch, capsys):
    root, db = tmp_path / "default_root", tmp_path / "default_db" / "store.db"
    monkeypatch.setattr(nse_commands, "default_paths", lambda: (root, db))
    root.mkdir()
    (root / LOCK_NAME).write_text("pid 77\n", encoding="ascii")
    spy = SpyTransport()

    code = main(["live-check", "--date", "2024-07-15", FLAG], transport=spy, clock=lambda: CLOCK_TIME, sleep=never_sleep)

    assert code == 2 and spy.calls == []
    assert "77" in capsys.readouterr().out


class ClockFailingOnCall:
    """CLOCK_TIME, except that the ``fail_on``-th read raises ``error`` (main reads once, the lock reads next)."""

    def __init__(self, fail_on: int, error: BaseException) -> None:
        self.fail_on, self.error, self.calls = fail_on, error, 0

    def __call__(self) -> datetime:
        self.calls += 1
        if self.calls == self.fail_on:
            raise self.error
        return CLOCK_TIME


BACKFILL_MON = ["backfill", "--from", "2024-07-15", "--to", "2024-07-15", FLAG]


@pytest.mark.parametrize("error", [RuntimeError("clock broke"), KeyboardInterrupt()], ids=["error", "ctrl-c"])
def test_the_lock_is_removed_when_the_clock_fails_while_it_is_written(error, tmp_path: Path):
    clock = ClockFailingOnCall(2, error)
    args = BACKFILL_MON + ["--root", str(tmp_path / "root"), "--db", str(tmp_path / "db" / "store.db")]

    if isinstance(error, KeyboardInterrupt):
        assert main(args, transport=SpyTransport(), clock=clock, sleep=never_sleep) == 130
    else:
        with pytest.raises(RuntimeError, match="clock broke"):
            main(args, transport=SpyTransport(), clock=clock, sleep=never_sleep)

    assert clock.calls == 2
    assert not (tmp_path / "root").exists()  # neither the lock nor the directory made for it is left behind


def test_the_lock_is_removed_when_writing_it_fails(tmp_path: Path, monkeypatch, capsys):
    import os

    real_write = os.write

    def write(fd, data):
        if bytes(data).startswith(b"pid "):  # the lock's own line; anything else (pytest's output) goes through
            raise OSError(28, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)

    code = run(BACKFILL_MON, tmp_path, SpyTransport())

    monkeypatch.undo()
    assert code == 2 and "No space left" in capsys.readouterr().out
    assert not (tmp_path / "root").exists()


def test_live_check_rejects_a_date_after_today_before_looking_at_the_lock(capsys):
    root, _ = nse_commands.default_paths()
    root.mkdir(parents=True)
    (root / LOCK_NAME).write_text("pid 77\n", encoding="ascii")

    code = main(["live-check", "--date", "2024-07-30", FLAG], transport=SpyTransport(), clock=lambda: CLOCK_TIME,
                sleep=never_sleep)

    out = capsys.readouterr().out
    assert code == 2
    assert "after today" in out and "77" not in out  # the date is the problem named, not the other run's lock
    assert (root / LOCK_NAME).read_text(encoding="ascii") == "pid 77\n"


def test_a_bad_live_check_date_takes_no_lock(monkeypatch):
    locked: list[Path] = []
    take_lock = nse_commands._run_lock

    def recording_lock(root, clock):
        locked.append(root)
        return take_lock(root, clock)

    monkeypatch.setattr(nse_commands, "_run_lock", recording_lock)

    assert main(["live-check", "--date", "2024-07-30", FLAG], transport=SpyTransport(), clock=lambda: CLOCK_TIME,
                sleep=never_sleep) == 2
    assert locked == []
    assert not nse_commands.default_paths()[0].exists()


# ---- relative paths ----------------------------------------------------------------------------------------------


def test_a_relative_root_and_db_are_stored_as_absolute_paths(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    code = main(
        ["backfill", "--from", "2024-07-15", "--to", "2024-07-15", "--root", "rel_root", "--db", "rel_db/s.db", FLAG],
        transport=served(MON),
        clock=lambda: CLOCK_TIME,
        sleep=never_sleep,
    )

    assert code == 0
    store = ArchiveStore(tmp_path / "rel_root", make_session_factory("sqlite:///" + (tmp_path / "rel_db" / "s.db").as_posix()))
    rows = store.rows(MON, MON)
    assert rows and all(Path(r.path).is_absolute() for r in rows)
    assert all(Path(r.path).is_relative_to(tmp_path / "rel_root") for r in rows)
