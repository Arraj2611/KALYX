"""Collector heartbeat: the poller records each finished pass, so a dead collector is noticed.

Check from a shell or a scheduler:  python -m laya_shadow.heartbeat --max-age-seconds 2700
Prints one line; exit code 0 when the last pass is recent enough, 1 otherwise.
"""
import argparse
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("laya_shadow.heartbeat")
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "heartbeat.json"
DEFAULT_MAX_AGE_SECONDS = 2700  # three missed 15-minute passes


@dataclass(frozen=True)
class HeartbeatStatus:
    ok: bool
    age_seconds: float | None
    last_counts: dict | None
    reason: str  # ok | stale | missing | corrupt | in_the_future


def write_heartbeat(path: Path, counts: dict, now: datetime) -> None:
    """Write atomically (temp file in the same directory, then os.replace) so a reader never sees half a file."""
    path = Path(path)
    payload = json.dumps({"at": now.isoformat(), "counts": counts})
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def record_heartbeat(path: Path, counts: dict) -> None:
    """Poller-side wrapper: a failure to write the heartbeat is logged, never raised."""
    try:
        write_heartbeat(path, counts, datetime.now(timezone.utc))
    except Exception:
        logger.exception("could not write heartbeat to %s", path)


def check_heartbeat(path: Path, max_age_seconds: int, now: datetime) -> HeartbeatStatus:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HeartbeatStatus(False, None, None, "missing")
    except OSError:
        return HeartbeatStatus(False, None, None, "corrupt")
    try:
        data = json.loads(raw)
        at = datetime.fromisoformat(data["at"])
        counts = data["counts"]
        if at.tzinfo is None or not isinstance(counts, dict):
            raise ValueError("bad heartbeat shape")
    except (ValueError, KeyError, TypeError):
        return HeartbeatStatus(False, None, None, "corrupt")
    age = (now - at).total_seconds()
    if age < 0:
        return HeartbeatStatus(False, age, counts, "in_the_future")
    if age > max_age_seconds:
        return HeartbeatStatus(False, age, counts, "stale")
    return HeartbeatStatus(True, age, counts, "ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--max-age-seconds", type=int, default=DEFAULT_MAX_AGE_SECONDS)
    args = parser.parse_args(argv)
    status = check_heartbeat(args.path, args.max_age_seconds, datetime.now(timezone.utc))
    age = "n/a" if status.age_seconds is None else f"{status.age_seconds:.0f}s"
    state = "OK" if status.ok else "ALERT"
    print(f"{state} collector heartbeat: {status.reason}, age {age}, max {args.max_age_seconds}s, last counts {status.last_counts}")
    return 0 if status.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
