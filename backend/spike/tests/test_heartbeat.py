import json
from datetime import datetime, timedelta, timezone

from laya_shadow.heartbeat import HeartbeatStatus, check_heartbeat, main, write_heartbeat

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
COUNTS = {"fetched": 12, "recorded": 3, "errors": 0}


def test_fresh_heartbeat_is_ok_and_echoes_counts(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, NOW - timedelta(seconds=60))
    status = check_heartbeat(path, 2700, NOW)
    assert status == HeartbeatStatus(ok=True, age_seconds=60.0, last_counts=COUNTS, reason="ok")


def test_heartbeat_past_the_limit_is_stale(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, NOW - timedelta(seconds=2701))
    status = check_heartbeat(path, 2700, NOW)
    assert not status.ok
    assert status.reason == "stale"
    assert status.age_seconds == 2701.0
    assert status.last_counts == COUNTS


def test_heartbeat_exactly_at_the_limit_is_still_ok(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, NOW - timedelta(seconds=2700))
    assert check_heartbeat(path, 2700, NOW).ok


def test_missing_file(tmp_path):
    status = check_heartbeat(tmp_path / "nope.json", 2700, NOW)
    assert status == HeartbeatStatus(ok=False, age_seconds=None, last_counts=None, reason="missing")


def test_invalid_json_is_corrupt(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_text("{not json", encoding="utf-8")
    status = check_heartbeat(path, 2700, NOW)
    assert not status.ok
    assert status.reason == "corrupt"


def test_wrong_shape_is_corrupt(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps({"at": "yesterday-ish", "counts": {}}), encoding="utf-8")
    assert check_heartbeat(path, 2700, NOW).reason == "corrupt"
    path.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert check_heartbeat(path, 2700, NOW).reason == "corrupt"


def test_heartbeat_dated_after_now_is_in_the_future(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, NOW + timedelta(seconds=30))
    status = check_heartbeat(path, 2700, NOW)
    assert not status.ok
    assert status.reason == "in_the_future"


def test_write_leaves_no_temp_file_and_overwrites(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, NOW - timedelta(seconds=500))
    write_heartbeat(path, {"fetched": 1}, NOW)
    assert [p.name for p in tmp_path.iterdir()] == ["heartbeat.json"]
    assert json.loads(path.read_text(encoding="utf-8"))["counts"] == {"fetched": 1}


def test_main_returns_zero_when_fresh(tmp_path, capsys):
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, COUNTS, datetime.now(timezone.utc))
    assert main(["--path", str(path), "--max-age-seconds", "2700"]) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_main_returns_one_when_stale_or_missing(tmp_path, capsys):
    path = tmp_path / "heartbeat.json"
    assert main(["--path", str(path)]) == 1
    assert "missing" in capsys.readouterr().out
    write_heartbeat(path, COUNTS, datetime.now(timezone.utc) - timedelta(hours=2))
    assert main(["--path", str(path), "--max-age-seconds", "2700"]) == 1
    out = capsys.readouterr().out
    assert "stale" in out and len(out.strip().splitlines()) == 1


def test_record_heartbeat_logs_and_never_raises(tmp_path, caplog):
    from laya_shadow.heartbeat import record_heartbeat

    record_heartbeat(tmp_path / "no_such_dir" / "heartbeat.json", COUNTS)  # must not raise
    assert "could not write heartbeat" in caplog.text
    good = tmp_path / "heartbeat.json"
    record_heartbeat(good, COUNTS)
    assert check_heartbeat(good, 2700, datetime.now(timezone.utc)).ok
