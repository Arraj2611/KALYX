"""Commands of the signal wing, run from ``backend/``: ``python -m app.signals record`` or ``run``.

Nothing here places an order. ``app.config`` (which reads ``backend/.env``) is imported only when the real
dependencies are built.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.markets.calendar import SESSIONS, MarketCalendar, load_holidays
from app.signals.cycle import CycleDeps, Decision, run_cycle
from app.signals.groww_data import GrowwData
from app.signals.models import Clock, DataError, MarketData
from app.signals.notify import Notifier, india_time, signal_text
from app.signals.settings import SignalSettings, load_settings
from app.signals.snapshot import Snapshot, save_snapshot, take_snapshot, usable_contracts
from app.signals.store import SignalStore
from app.signals.watcher import Watcher
from harness.clock import system_clock
from harness.store import EventStore, make_session_factory

_BACKEND = Path(__file__).resolve().parents[2]
SETTINGS_PATH = _BACKEND / "config" / "signals.yaml"
HOLIDAYS_PATH = _BACKEND / "config" / "market_holidays.yaml"
DATA_DIR = _BACKEND / "data" / "signals"  # git-ignored: the instrument cache and the databases
STORE_PATH = DATA_DIR / "signals.db"  # decisions and signals
KILL_FLAG_PATH = DATA_DIR / "kill.flag"  # while it is there, every new signal is blocked

_IST = ZoneInfo("Asia/Kolkata")
_LONGEST_WAIT_SECONDS = 60.0  # before the open the clock is looked at this often, so a computer that slept recovers
_SHOWN_ERROR_LENGTH = 200  # of the first error, on a snapshot's line
_FLUSH_SECONDS = 10.0  # on the way out, the longest wait for alerts still being sent


class SetupError(RuntimeError):
    """Why a command cannot start. Its text is shown as it is, so it never holds a value of a setting."""


@dataclass(frozen=True)
class Deps:
    """Everything a command works with."""

    settings: SignalSettings
    data: MarketData
    events: EventStore
    holidays: Mapping[str, set[date]]
    holidays_path: Path
    clock: Clock
    sleep: Callable[[float], None]
    store: SignalStore
    kill_flag: Path
    alerts_in_background: bool = True  # tests send them on the calling thread, so the output keeps its order


def build_deps() -> Deps:
    """The real ones. Nothing is sent anywhere until a command asks for data."""
    from app.config import settings as app_settings  # here, because importing it reads backend/.env

    api_key, totp_secret = app_settings.GROWW_API_KEY, app_settings.GROWW_TOTP_SECRET
    if any(key is None or not key.get_secret_value().strip() for key in (api_key, totp_secret)):
        raise SetupError("set GROWW_API_KEY and GROWW_TOTP_SECRET in backend/.env and run from backend/")
    settings = load_settings(SETTINGS_PATH)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Deps(
        settings=settings,
        data=GrowwData(api_key, totp_secret, DATA_DIR, system_clock, settings),
        events=EventStore(make_session_factory(f"sqlite:///{(DATA_DIR / 'snapshots.db').as_posix()}")),
        holidays=load_holidays(str(HOLIDAYS_PATH)),
        holidays_path=HOLIDAYS_PATH,
        clock=system_clock,
        sleep=time.sleep,
        store=SignalStore(STORE_PATH),
        kill_flag=KILL_FLAG_PATH,
    )


# --- the market day -----------------------------------------------------------------------------------------------


def _each_cycle_while_open(
    deps: Deps, one_cycle: Callable[[], None], *, run_again: str, nothing: str, ended: str,
    between: Optional[Callable[[datetime], None]] = None,
) -> int:
    """Call ``one_cycle`` once a cycle while the market is open; wait for the open, stop after the close. The three
    texts finish the lines said when it cannot start, has nothing to do today, and has reached the close.
    ``between`` is given the time the next cycle is due and returns at or after it; without it, it is slept to."""
    today = deps.clock().astimezone(_IST).date()
    if not any(day.year == today.year for day in deps.holidays.get("NSE", ())):
        _say(f"No NSE holiday is listed for {today.year} in {deps.holidays_path}: "
             f"add the exchange's list, then {run_again}.")
        return 2
    calendar = MarketCalendar(dict(deps.holidays))
    session = SESSIONS["NSE"]
    waiting_said = False
    while True:
        started = deps.clock()
        if not calendar.is_open("NSE", started):
            local = started.astimezone(_IST)
            opens = datetime.combine(local.date(), session.open, tzinfo=_IST)
            if not calendar.is_open("NSE", opens):
                _say(f"NSE has no trading on {local.date().isoformat()}: {nothing}.")
                return 0
            if started >= opens:
                _say(f"NSE is closed for {local.date().isoformat()}: {ended}.")
                return 0
            if not waiting_said:
                _say(f"Waiting for the market to open at {session.open:%H:%M} IST.")
                waiting_said = True
            deps.sleep(min((opens - started).total_seconds(), _LONGEST_WAIT_SECONDS))
            continue
        one_cycle()
        due = started + timedelta(seconds=deps.settings.cycle_seconds)
        if between is None:
            deps.sleep(max(0.0, (due - deps.clock()).total_seconds()))
        else:
            between(due)


# --- record -------------------------------------------------------------------------------------------------------


def record(deps: Deps) -> int:
    """Take and save one snapshot a cycle while the market is open; wait for the open, stop after the close."""
    return _each_cycle_while_open(
        deps, lambda: _record_once(deps),
        run_again="run record again", nothing="nothing to record", ended="recording has ended",
    )


def _record_once(deps: Deps) -> None:
    """One cycle. Whatever goes wrong is said in one line and left for the next cycle."""
    try:
        snap = take_snapshot(deps.data, deps.clock, deps.settings)
        save_snapshot(deps.events, snap)
        _say(_line(snap, deps.settings))
    except Exception as error:
        # A DataError's text has the secrets removed; any other error's text could hold anything, so only its type.
        reason = _one_line(str(error)) if isinstance(error, DataError) else type(error).__name__
        _say(f"{india_time(deps.clock())}  cycle failed: {reason}")


def _line(snap: Snapshot, settings: SignalSettings) -> str:
    index = "-" if snap.index_price is None else f"{snap.index_price:.2f}"
    usable = len(usable_contracts(snap, snap.taken_at, settings))
    line = (f"{india_time(snap.taken_at)}  index {index}  expiry {snap.expiry.isoformat()}  "
            f"usable {usable} of {len(snap.quotes)}  errors {len(snap.errors)}")
    if snap.errors:  # why, without opening the database; these texts come from DataError, so hold no secret
        line += f": {_one_line(snap.errors[0])[:_SHOWN_ERROR_LENGTH]}"
    return line


# --- run ----------------------------------------------------------------------------------------------------------


def run(deps: Deps) -> int:
    """The dry run: decide once a cycle while the market is open, record it and print it, and between cycles watch
    what is open every few seconds. Its alerts are printed and never sent, and every one says not to trade.

    The watcher starts by closing what an earlier day left open and saying what it watches; after the close it
    closes what is left. Whatever goes wrong in it is said in one line and watching goes on. On the way out, alerts
    still being sent are given a short wait, and those not delivered are named.
    """
    cycle = CycleDeps(
        data=deps.data, events=deps.events, store=deps.store, calendar=MarketCalendar(dict(deps.holidays)),
        clock=deps.clock, settings=deps.settings, kill_flag=deps.kill_flag, alerts_ok=lambda: True, dry_run=True,
    )
    printer = _DecisionPrinter()
    watcher = Watcher(
        deps.data, deps.store, Notifier(None, out=_say, dry_run=True), deps.clock, deps.settings,
        background=deps.alerts_in_background, out=_say,
    )

    def watch(step: Callable[[], None]) -> None:
        try:
            step()
        except Exception as error:  # a DataError's text has the secrets removed; any other, only its type
            reason = _one_line(str(error)) if isinstance(error, DataError) else type(error).__name__
            _say(f"{india_time(deps.clock())}  watch failed: {reason}")

    def decide() -> None:
        try:
            printer.show(run_cycle(cycle))
        except Exception as error:  # run_cycle records its own failures; this is for whatever is left
            _say(f"{india_time(deps.clock())}  cycle failed: {type(error).__name__}")

    def watch_until(due: datetime) -> None:
        """At once, then every few seconds while anything is open; otherwise straight to the next cycle."""
        while True:
            watch(watcher.tick)
            left = (due - deps.clock()).total_seconds()
            if left <= 0:
                return
            deps.sleep(min(left, deps.settings.watch_seconds) if watcher.watching else left)
            if deps.clock() >= due:  # the cycle comes first; the watcher looks again right after it
                return

    try:
        watch(watcher.announce_restart)
        code = _each_cycle_while_open(
            deps, decide, run_again="start run again", nothing="nothing to decide", ended="the dry run has ended",
            between=watch_until,
        )
        watch(watcher.tick)  # after the close what is still open is closed as unscored
        return code
    finally:
        for line in watcher.close(_FLUSH_SECONDS):
            _say(line)


class _DecisionPrinter:
    """Prints each signal that is not published, and each "no trade" that differs from the line before it. A
    published signal is the watcher's first alert, and its notifier prints it."""

    def __init__(self) -> None:
        self._last_no_trade: Optional[str] = None  # the reason, while nothing else has been printed since

    def show(self, decision: Decision) -> None:
        if decision.signal is not None:
            if decision.signal.kind != "published":
                _say(signal_text(decision.signal, decision.reason))
            self._last_no_trade = None
        elif not decision.recorded or decision.reason != self._last_no_trade:
            _say(f"{india_time(decision.at)}  no trade: {decision.reason}")
            self._last_no_trade = decision.reason if decision.recorded else None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _say(text: str) -> None:
    print(text, flush=True)  # at once, also when the output goes to a file


# --- commands -----------------------------------------------------------------------------------------------------

_COMMANDS: dict[str, tuple[Callable[[Deps], int], str]] = {
    "record": (record, "save a snapshot of the NIFTY option market every cycle while it is open"),
    "run": (run, "dry run: decide every cycle while the market is open, record and print it, and watch what is "
                 "open; do not trade it"),
}


def main(argv: Optional[Sequence[str]] = None, *, deps_factory: Callable[[], Deps] = build_deps) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.signals",
                                     description="NIFTY option signal wing. It never places an order.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, text) in _COMMANDS.items():
        commands.add_parser(name, help=text, description=text)
    arguments = parser.parse_args(argv)
    try:
        try:
            deps = deps_factory()
        except SetupError as error:
            _say(f"Cannot start: {error}")
            return 2
        except Exception as error:  # its text could quote a setting, so only its type is shown
            _say(f"Cannot start: {type(error).__name__}. Run from backend/ and check backend/.env and config/.")
            return 2
        return _COMMANDS[arguments.command][0](deps)
    except KeyboardInterrupt:
        _say("Stopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
