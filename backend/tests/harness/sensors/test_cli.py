"""The NSE archive CLI against a scripted fake transport. No network, no wall clock, no real sleeping."""

from __future__ import annotations

import re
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


def test_default_paths_are_independent_of_the_cwd(tmp_path: Path, monkeypatch):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    backend = Path(nse_commands.__file__).resolve().parents[2]

    monkeypatch.chdir(first)
    from_first = nse_commands.default_paths()
    monkeypatch.chdir(second)
    from_second = nse_commands.default_paths()

    assert from_first == from_second
    root, db = from_first
    assert root.is_absolute() and db.is_absolute()
    assert root == backend / "data" / "nse_archive"
    assert db == backend / "data" / "harness_store.db"
    assert backend.name == "backend" and (backend / "harness").is_dir()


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
    gitignore = Path(nse_commands.__file__).resolve().parents[2] / "data" / ".gitignore"

    assert gitignore.is_file()
    assert gitignore.read_text(encoding="utf-8").splitlines() == ["*", "!.gitignore"]
