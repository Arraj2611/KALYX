"""Commands of the signal wing, run from ``backend/``: ``python -m app.signals <command>``. See ``README.md``.

``run`` and ``record`` work through the market day and hold a lock, one at a time. The owner's other commands only
read, report and set the kill flag, and may be used while a ``run`` works. Exit codes: 0 done, 2 refused or failed.

Nothing here places an order. ``app.config`` (which reads ``backend/.env``) is imported only when the real
dependencies are built.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.alerts.factory import build_alert_service
from app.alerts.telegram import TelegramAlertService
from app.markets.calendar import SESSIONS, MarketCalendar, load_holidays
from app.signals.console import Console, quick_edit_off
from app.signals.costs import load_costs
from app.signals.cycle import CycleDeps, Decision, kill_is_on, run_cycle
from app.signals.groww_data import GrowwData
from app.signals.lock import DRY_RUN_RUN, HAND_TRADING_RUN, RECORD, LockHeld, lock_holder, run_lock
from app.signals.models import Clock, DataError, MarketData
from app.signals.notify import DRY_RUN, Notifier, india_time, msg_kill_on, signal_text
from app.signals.owner import Refused, after_report, position_reminders, record_report, status_lines
from app.signals.report import report_lines, save_report
from app.signals.settings import SignalSettings, load_settings
from app.signals.snapshot import Snapshot, save_snapshot, take_snapshot, usable_contracts
from app.signals.store import SignalStore
from app.signals.watcher import Watcher
from harness.clock import system_clock
from harness.store import EventStore, make_session_factory

_BACKEND = Path(__file__).resolve().parents[2]
SETTINGS_PATH = _BACKEND / "config" / "signals.yaml"
HOLIDAYS_PATH = _BACKEND / "config" / "market_holidays.yaml"
COSTS_PATH = _BACKEND / "config" / "signal_costs.yaml"  # broker charges, apart from the settings: see costs.py
DATA_DIR = _BACKEND / "data" / "signals"  # git-ignored: the instrument cache and the databases
STORE_PATH = DATA_DIR / "signals.db"  # decisions and signals
KILL_FLAG_PATH = DATA_DIR / "kill.flag"  # while it is there, every new signal is blocked
LOCK_PATH = DATA_DIR / "run.lock"  # held by run and record

_IST = ZoneInfo("Asia/Kolkata")
_LONGEST_WAIT_SECONDS = 60.0  # before the open the clock is looked at this often, so a computer that slept recovers
_SHOWN_ERROR_LENGTH = 200  # of the first error, on a snapshot's line
_FLUSH_SECONDS = 10.0  # on the way out, the longest wait for alerts still being sent
_CONSOLE_WAIT_SECONDS = 10.0  # on the way out, the longest wait for lines not yet written to a blocked console
_TELEGRAM_SETTINGS = "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in backend/.env and run from backend/"
_DRY_RUN_BANNER = (
    f"=== {DRY_RUN} ===",
    "Signals and alerts are only printed here. Nothing is sent to your phone.",
)
_HAND_TRADING_BANNER = (
    "=== HAND TRADING: real money, you place every order ===",
    "After you buy, place your own stop order with the broker at the signal's stop price. This system never places "
    "an order, and its alerts can be late or missed: your stop order is the protection.",
    "Signals are UNPROVEN. You can lose money. This is not financial advice.",
)
_NO_PHONE_WARNING = (
    "!!! WARNING: the start-up test message did not reach Telegram. ALERTS MAY NOT REACH YOUR PHONE. !!!",
    "!!! A hand-trading position is open, so watching starts anyway: every alert is printed here and tried on your "
    "phone again and again. Keep this window in view and check your stop order at the broker. !!!",
    "!!! No new signal is published until a test message arrives (alerts_unavailable). !!!",
)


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
    run_lock: Path
    alerts: Optional[TelegramAlertService] = None  # None unless both Telegram settings are there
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
        run_lock=LOCK_PATH,
        alerts=build_alert_service(app_settings),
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
        # Never longer than a cycle: a clock set back must not hold up the next one.
        due = min(started, deps.clock()) + timedelta(seconds=deps.settings.cycle_seconds)
        if between is None:
            deps.sleep(min(float(deps.settings.cycle_seconds), max(0.0, (due - deps.clock()).total_seconds())))
        else:
            between(due)


# --- record -------------------------------------------------------------------------------------------------------


def record(deps: Deps) -> int:
    """Take and save one snapshot a cycle while the market is open; wait for the open, stop after the close."""
    return _alone(deps, RECORD, lambda: _each_cycle_while_open(
        deps, lambda: _record_once(deps),
        run_again="run record again", nothing="nothing to record", ended="recording has ended",
    ))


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


def run(deps: Deps, *, hand_trading: bool = False) -> int:
    """Decide once a cycle while the market is open, record it and print it, and between cycles watch what is open
    every few seconds. Without ``hand_trading`` it is a dry run: alerts are printed and never sent, and every one
    says not to trade. With it, alerts go to the phone for the owner to trade by hand; it starts only when both
    Telegram settings are there and a test message arrives, and each signal is published only after another one has.
    When that first test message does not arrive but a hand-trading position of today is open, it starts anyway with
    a loud warning, to watch that position; new signals stay blocked until a test message arrives.

    The watcher starts by closing what an earlier day left open and saying what it watches; after the close it
    closes what is left. Whatever goes wrong in it is said in one line and watching goes on. On the way out, alerts
    still being sent are given a short wait, and those not delivered are named.
    """
    if hand_trading and deps.alerts is None:
        _say(f"Cannot start hand trading: {_TELEGRAM_SETTINGS}.")
        return 2
    doing = HAND_TRADING_RUN if hand_trading else DRY_RUN_RUN
    return _alone(deps, doing, lambda: _run_alone(deps, hand_trading))


def _run_alone(deps: Deps, hand_trading: bool) -> int:
    """``run`` once it holds the lock."""
    dry_run = not hand_trading
    notifier = Notifier(None if dry_run else deps.alerts, out=_PrintsSignalsOnce(), dry_run=dry_run)
    if hand_trading and not notifier.ping():
        if not _hand_trading_position_open(deps):
            _say("Cannot start hand trading: the start-up test message did not reach Telegram. Check both Telegram "
                 "settings and your connection, then try: python -m app.signals test-alert")
            _say("Nothing is watching: if you hold a position, check your stop order at the broker.")
            return 2
        for line in _NO_PHONE_WARNING:
            _say(line)
    for line in _HAND_TRADING_BANNER if hand_trading else _DRY_RUN_BANNER:
        _say(line)
    if kill_is_on(deps.kill_flag):
        _say("Kill switch is on: no new signal will be published until: python -m app.signals resume")
    if hand_trading:
        _remind_of_positions(deps)
    printer = _DecisionPrinter()
    watcher = Watcher(
        deps.data, deps.store, notifier, deps.clock, deps.settings,
        dry_run=dry_run, background=deps.alerts_in_background, out=_say,
    )

    def alerts_ok() -> bool:
        """The test message right before publishing. When it arrives, what waits is sent at once: a signal must not
        wait out the retry wait left from earlier failures."""
        arrived = notifier.ping()
        if arrived:
            watcher.alerts_arrived()
        return arrived

    cycle = CycleDeps(
        data=deps.data, events=deps.events, store=deps.store, calendar=MarketCalendar(dict(deps.holidays)),
        clock=deps.clock, settings=deps.settings, kill_flag=deps.kill_flag, alerts_ok=alerts_ok, dry_run=dry_run,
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
        """At once, then every few seconds while anything is open; otherwise straight to the next cycle. Never
        longer than a cycle, also when the clock is set back meanwhile."""
        cycle_length = timedelta(seconds=deps.settings.cycle_seconds)
        while True:
            watch(watcher.tick)
            due = min(due, deps.clock() + cycle_length)
            left = (due - deps.clock()).total_seconds()
            if left <= 0:
                return
            deps.sleep(min(left, deps.settings.watch_seconds) if watcher.watching else left)
            if deps.clock() >= due:  # the cycle comes first; the watcher looks again right after it
                return

    try:
        watch(watcher.announce_restart)
        code = _each_cycle_while_open(
            deps, decide, run_again="start run again", nothing="nothing to decide",
            ended=f"the {'dry run' if dry_run else 'hand-trading run'} has ended",
            between=watch_until,
        )
        watch(watcher.tick)  # after the close what is still open is closed as unscored
        if code == 0:
            _report_at_close(deps)
        return code
    finally:
        for line in watcher.close(_FLUSH_SECONDS):
            _say(line)
        if hand_trading:
            _remind_of_positions(deps)
            _say("Nothing is watching now. If you hold a position, check your stop order at the broker.")


def _report_at_close(deps: Deps) -> None:
    """The day's score report, once the market has closed and the watcher has settled what was open. It is only a
    report: whatever goes wrong is said in one line and ``run`` still ends with code 0."""
    try:
        day = deps.clock().astimezone(_IST).date()
        if deps.store.decisions(day):
            _print_and_save_report(deps, day)
    except Exception as error:  # a costs-file error names its setting; any other, only its type
        _say(f"report failed: {error if isinstance(error, ValueError) else type(error).__name__}")


def _hand_trading_position_open(deps: Deps) -> bool:
    """Whether today holds a hand-trading position that a run would watch: a published signal still open in the
    system's record, or one the owner reported taking and has not reported closing."""
    today = deps.clock().astimezone(_IST).date()

    def of_today(made) -> bool:
        return made is not None and made.created_at.astimezone(_IST).date() == today

    try:
        if any(made.kind == "published" and of_today(made) for made in deps.store.open_signals(False)):
            return True
        return any(of_today(deps.store.signal(held.signal_id)) for held in deps.store.open_positions(False))
    except Exception as error:  # when it cannot be read, assume one is open: watching is the safer side
        _say(f"Open positions could not be read: {type(error).__name__}")
        return True


def _remind_of_positions(deps: Deps) -> None:
    try:
        for line in position_reminders(deps.store, deps.clock(), dry_run=False):
            _say(line)
    except Exception as error:  # only a reminder: it must not stop the run, nor hide why it is ending
        _say(f"Open positions could not be read: {type(error).__name__}")


def _alone(deps: Deps, doing: str, work: Callable[[], int]) -> int:
    """``work`` while holding the lock; refused when another process holds it. Meanwhile the console cannot hold up
    the work: QuickEdit is off and lines are written by a thread of their own."""
    try:
        with run_lock(deps.run_lock, doing), _console_apart():
            return work()
    except LockHeld as held:
        who = held.holder
        named = "unknown PID" if who.pid is None else f"PID {who.pid}: {who.doing}"
        _say(f"Cannot start: another process holds the lock ({named}); only one run or record at a time. If that "
             f"process is no longer running (its window was closed), delete {deps.run_lock} and start again.")
        return 2


class _DecisionPrinter:
    """Prints each signal that is not published, and each "no trade" that differs from the line before it. A
    published signal is the watcher's first alert, and its notifier prints it. A "no trade" whose snapshot had errors
    shows the first, so that why data is missing is seen without opening the database."""

    def __init__(self) -> None:
        self._last_no_trade: Optional[str] = None  # what was said, while nothing else has been printed since

    def show(self, decision: Decision) -> None:
        if decision.signal is not None:
            if decision.signal.kind != "published":
                _say(signal_text(decision.signal, decision.reason))
            self._last_no_trade = None
            return
        said = decision.reason
        if decision.first_error and not said.startswith("cycle_failed"):  # a failure already says its own error
            said += f"  (first error: {_one_line(decision.first_error)[:_SHOWN_ERROR_LENGTH]})"
        if not decision.recorded or said != self._last_no_trade:
            _say(f"{india_time(decision.at)}  no trade: {said}")
            self._last_no_trade = said if decision.recorded else None


class _PrintsSignalsOnce:
    """Where the notifier prints. A live notifier prints a message at every attempt to send it; a signal is shown in
    full only the first time, so that one signal is not read as two."""

    def __init__(self) -> None:
        self._shown: set[str] = set()  # the first lines of the signals shown

    def __call__(self, text: str) -> None:
        first = text.split("\n", 1)[0]
        if first.startswith("SIGNAL "):
            if first in self._shown:
                _say(f"SIGNAL {first.split()[1]}: trying your phone again (shown above).")
                return
            self._shown.add(first)
        _say(text)


def _one_line(text: str) -> str:
    return " ".join(text.split())


_console: Optional[Console] = None  # while run or record works: lines are handed to it and the work goes on


@contextmanager
def _console_apart() -> Iterator[None]:
    """QuickEdit off and lines written on their own thread while inside; on the way out what is left is written,
    waiting a bounded time for a console that is blocked."""
    global _console
    with quick_edit_off():
        _console = Console(_print)
        try:
            yield
        finally:
            console, _console = _console, None
            console.close(_CONSOLE_WAIT_SECONDS)


def _say(text: str) -> None:
    console = _console
    if console is None:
        _print(text)
    else:
        console.say(text)


def _print(text: str) -> None:
    print(text, flush=True)  # at once, also when the output goes to a file


# --- the owner's commands -----------------------------------------------------------------------------------------
# None of these takes the lock: they are used while a run works.


def send_test_alert(deps: Deps) -> int:
    if deps.alerts is None:
        _say(f"No test message sent: {_TELEGRAM_SETTINGS}.")
        return 2
    if not Notifier(deps.alerts, out=_say, dry_run=False).ping():
        return 2
    _say("The test message was delivered. Check that it is on your phone.")
    return 0


def status(deps: Deps) -> int:
    holder = lock_holder(deps.run_lock)
    for line in status_lines(deps.store, deps.kill_flag, holder, deps.alerts is not None, deps.clock()):
        _say(line)
    return 0


def _make_kill_flag(flag: Path) -> bool:
    """Whether the kill flag is there; when it cannot be made, says NOT stopped and how to make it by hand."""
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        return True
    except OSError as error:
        _say(f"NOT stopped: the kill flag {flag} could not be made ({type(error).__name__}). Make it by hand in "
             f'PowerShell: New-Item -ItemType File "{flag}"   or close the run window to stop signals.')
        return False


def _stop_first(deps_factory: Callable[[], Deps]) -> int:
    """``stop`` before anything can fail: the kill flag is made at the package's own path first, then the settings
    and keys are loaded only to tell the phone. The stop stands whether or not they load."""
    if not _make_kill_flag(KILL_FLAG_PATH):
        return 2
    try:
        deps = deps_factory()
    except Exception as error:  # a SetupError's text names no value; any other's could, so only its type
        why = str(error) if isinstance(error, SetupError) else type(error).__name__
        _say(msg_kill_on())
        _say(f"This was not sent to your phone: the settings could not be loaded ({why}).")
        return 0
    return stop(deps)


def stop(deps: Deps) -> int:
    """Make the kill flag, then tell the phone. The stop stands whether or not the message arrives."""
    if not _make_kill_flag(deps.kill_flag):
        return 2
    if deps.alerts is None:
        _say(msg_kill_on())
        _say(f"This was not sent to your phone: {_TELEGRAM_SETTINGS}.")
    else:
        Notifier(deps.alerts, out=_say, dry_run=False).send(msg_kill_on())
    return 0


def resume(deps: Deps) -> int:
    was_on = kill_is_on(deps.kill_flag)
    try:
        deps.kill_flag.unlink(missing_ok=True)
    except OSError:
        pass  # looked at below
    if kill_is_on(deps.kill_flag):
        _say(f"The kill switch is still on: {deps.kill_flag} could not be removed.")
        return 2
    _say("Kill switch is off: new signals may be published." if was_on else "The kill switch was not on.")
    return 0


def report(deps: Deps, action: str, signal_id: str, price: Optional[str]) -> int:
    """Record what the owner did, or refuse and change nothing. The watcher alone sends what follows from it."""
    now = deps.clock()
    try:
        recorded = record_report(deps.store, signal_id.strip(), action, price, now)
    except Refused as refused:
        _say(f"Refused: {refused}. Nothing was changed.")
        for line in refused.advice:
            _say(line)
        return 2
    for line in after_report(recorded, lock_holder(deps.run_lock), now, deps.settings):
        _say(line)
    return 0


def _print_and_save_report(deps: Deps, day: date) -> Path:
    lines = report_lines(deps.store, day, load_costs(COSTS_PATH), deps.settings.version)
    path = save_report(DATA_DIR / "reports", day, lines)  # DATA_DIR is read here so that tests may repoint it
    for line in lines:
        _say(line)
    _say(f"Report saved: {path}")
    return path


def score_report(deps: Deps, day_text: Optional[str]) -> int:
    """Print and save the score report of a day (default: today in India). It reads only, so it may be used while a
    ``run`` works. Named apart from ``report``, which records what the owner did."""
    if day_text is None:
        day = deps.clock().astimezone(_IST).date()
    else:
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_text) is None:
                raise ValueError
            day = date.fromisoformat(day_text)
        except ValueError:
            _say("Refused: DAY must be YYYY-MM-DD")
            return 2
    try:
        _print_and_save_report(deps, day)
    except ValueError as error:  # a costs file that cannot be used: its text names the setting, never a value
        _say(f"Refused: {error}")
        return 2
    return 0


# --- the command line ---------------------------------------------------------------------------------------------

_Command = Callable[[Deps, argparse.Namespace], int]

_COMMANDS: dict[str, tuple[_Command, str, tuple[str, ...]]] = {  # name: what runs it, its help, what it takes
    "record": (lambda deps, given: record(deps),
               "save a snapshot of the NIFTY option market every cycle while it is open", ()),
    "run": (lambda deps, given: run(deps, hand_trading=given.hand_trading),
            "dry run (do not trade) unless --hand-trading: decide every cycle while the market is open and watch "
            "what is open", ()),
    "test-alert": (lambda deps, given: send_test_alert(deps), "send one test message to your phone", ()),
    "status": (lambda deps, given: status(deps), "what is running, and today's decisions and signals", ()),
    "took": (lambda deps, given: report(deps, "took", given.id, given.price),
             "report that you bought a signal, and at what price", ("id", "price")),
    "skipped": (lambda deps, given: report(deps, "skipped", given.id, None),
                "report that you did not trade a signal", ("id",)),
    "closed": (lambda deps, given: report(deps, "closed", given.id, given.price),
               "report that you sold what you took, and at what price", ("id", "price")),
    "report": (lambda deps, given: score_report(deps, given.day),
               "the day's score: what the signals did, and whether the rule beats its random baseline", ()),
    "stop": (lambda deps, given: stop(deps), "turn the kill switch on: no new signal is published", ()),
    "resume": (lambda deps, given: resume(deps), "turn the kill switch off", ()),
}


def main(argv: Optional[Sequence[str]] = None, *, deps_factory: Callable[[], Deps] = build_deps) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.signals",
                                     description="NIFTY option signal wing. It never places an order.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, text, takes) in _COMMANDS.items():
        # allow_abbrev off: hand trading starts only when its flag is typed in full
        command = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        for argument in takes:
            command.add_argument(argument, metavar=argument.upper())
        if name == "report":
            command.add_argument("day", nargs="?", metavar="DAY", help="YYYY-MM-DD, default today in India")
        if name == "run":
            command.add_argument("--hand-trading", action="store_true",
                                 help="send alerts to your phone so that you can trade them by hand, with real money")
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "stop":
            try:
                return _stop_first(deps_factory)
            except Exception as error:  # only its type
                _say(f"stop failed: {type(error).__name__}.")
                return 2
        try:
            deps = deps_factory()
        except SetupError as error:
            _say(f"Cannot start: {error}")
            return 2
        except Exception as error:  # its text could quote a setting, so only its type is shown
            _say(f"Cannot start: {type(error).__name__}. Run from backend/ and check backend/.env and config/.")
            return 2
        try:
            return _COMMANDS[arguments.command][0](deps, arguments)
        except Exception as error:  # likewise only its type
            _say(f"{arguments.command} failed: {type(error).__name__}.")
            if arguments.command == "run":
                _say("Nothing is watching: if you hold a position, check your stop order at the broker.")
            return 2
    except KeyboardInterrupt:
        _say("Stopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
