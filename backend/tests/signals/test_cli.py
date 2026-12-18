"""The owner's commands, the hand-trading gate and the run lock. After these a person trades real money by hand, so
every doubt must end in a refusal or a block.

Fake market and fake phone, a clock that moves only while a command sleeps, every file under ``tmp_path``. Nothing
here uses the network, reads ``backend/.env`` or touches ``backend/data``.
"""

import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.alerts.telegram import TelegramAlertService
from app.signals import __main__ as command
from app.signals import notify
from app.signals.watcher import Watcher
from tests.signals.test_cycle import (
    BACKEND, BREAKOUT, CALL, DOWN, SECRET, TODAY, UP, Dry, Wing, interrupt, ist, market, quiet, stored_signal,
)

ID = "20261127-0936-01"


class Phone:
    """Stands for the Telegram service. ``answer`` says whether a text arrives; ``texts`` has every one asked for."""

    def __init__(self, answer=lambda text: True) -> None:
        self.answer = answer
        self.texts: list[str] = []

    async def deliver(self, text: str) -> bool:
        self.texts.append(text)
        return self.answer(text)

    def heads(self) -> list[str]:
        return [text.splitlines()[0] for text in self.texts]


def is_test_message(text: str) -> bool:
    return "test message" in text


@pytest.fixture(autouse=True)
def kill_flag_in_tmp(tmp_path, monkeypatch):
    """``stop`` makes the flag at the package's path first: here, the one the fake dependencies use."""
    monkeypatch.setattr(command, "KILL_FLAG_PATH", tmp_path / "kill.flag")


class Cli(Dry):
    """Any command, on a fake market and a fake phone."""

    def __init__(self, tmp_path: Path, start=BREAKOUT, data_at=None, phone="working") -> None:
        super().__init__(tmp_path, start, data_at)
        self.phone = Phone() if phone == "working" else phone
        self.lock = tmp_path / "run.lock"

    def deps(self) -> command.Deps:
        made = super().deps()
        return command.Deps(**{**made.__dict__, "alerts": self.phone, "run_lock": self.lock})

    def do(self, *arguments: str) -> int:
        return command.main(list(arguments), deps_factory=self.deps)

    def add(self, signal_id: str = ID, **changed):
        """A call published at 09:36 for hand trading: limit 140.55, stop 91.35, target 238.95."""
        values = dict(
            state="pending", dry_run=False, created_at=ist(9, 36, 30), direction="UP", symbol=CALL, strike=25800.0,
            limit=140.55, stop=91.35, target=238.95, invalidation=25620.0, valid_until=ist(9, 39, 30),
            premium_total=9135.75, loss_at_stop=3198.0,
        )
        values.update(changed)
        made = stored_signal(signal_id, **values)
        self.wing.store.add_signal(made)
        return made

    def reports(self, signal_id: str = ID) -> list[tuple]:
        return [(report.action, report.price) for report in self.wing.store.reports(signal_id)]

    def until(self, moment) -> None:
        """Let the command sleep up to ``moment``, then press Ctrl-C."""

        def sleep(seconds):
            if self.clock() >= moment:
                raise KeyboardInterrupt
            Dry.sleep(self, seconds)

        self.sleep = sleep


# --- the hand-trading gate ----------------------------------------------------------------------------------------


def test_hand_trading_refuses_without_telegram_settings(tmp_path, capsys):
    cli = Cli(tmp_path, phone=None)

    assert cli.do("run", "--hand-trading") == 2

    out = capsys.readouterr().out
    assert "TELEGRAM_BOT_TOKEN" in out and "TELEGRAM_CHAT_ID" in out and "HAND TRADING:" not in out
    assert cli.wing.signals() == [] and cli.wing.decisions() == [] and cli.slept == []
    assert not cli.lock.exists()


def test_hand_trading_refuses_when_the_test_message_fails(tmp_path, capsys):
    cli = Cli(tmp_path, phone=Phone(answer=lambda text: False))

    assert cli.do("run", "--hand-trading") == 2

    out = capsys.readouterr().out
    assert "test message did not reach Telegram" in out and "Nothing is watching" in out
    assert "HAND TRADING:" not in out
    assert len(cli.phone.texts) == 1 and is_test_message(cli.phone.texts[0])
    assert cli.wing.signals() == [] and cli.wing.decisions() == [] and cli.slept == []
    assert not cli.lock.exists()


@pytest.mark.parametrize("position", ["system", "owner"])
def test_with_telegram_down_hand_trading_still_watches_an_open_position_and_publishes_nothing(
    tmp_path, capsys, position,
):
    cli = Cli(tmp_path, phone=Phone(answer=lambda text: False))
    if position == "system":
        cli.add(state="filled", fill_price=140.55)  # published today, open in the system's record
    else:
        cli.add(state="expired")
        cli.wing.store.add_report(ID, "took", 141.0, ist(9, 37))
    cli.until(ist(9, 37, 40))

    assert cli.do("run", "--hand-trading") == 130

    out = capsys.readouterr().out
    assert "did not reach Telegram" in out and "watching starts anyway" in out and "HAND TRADING:" in out
    assert cli.wing.decisions() and all(d.status != "published" for d in cli.wing.decisions())
    assert not any(text.startswith("SIGNAL") for text in cli.phone.texts)
    assert any(text.startswith("Watcher restarted") and ID in text for text in cli.phone.texts)  # tried
    if position == "owner":
        assert "YOUR LEVELS" in out


@pytest.mark.parametrize("changed", [
    dict(),  # nothing at all
    dict(created_at=ist(10, 0, day=26), state="filled", fill_price=140.55),  # only an earlier day's
])
def test_with_telegram_down_and_no_position_of_today_hand_trading_refuses(tmp_path, capsys, changed):
    cli = Cli(tmp_path, phone=Phone(answer=lambda text: False))
    if changed:
        cli.add("20261126-1000-01", **changed)
        cli.wing.store.add_report("20261126-1000-01", "took", 141.0, ist(10, 1, day=26))

    assert cli.do("run", "--hand-trading") == 2

    assert "Cannot start hand trading" in capsys.readouterr().out and cli.wing.decisions() == []


def test_a_signal_is_sent_at_once_when_the_test_message_before_it_arrives(tmp_path):
    # The restart announcement fails, so the sender waits before trying again; the test message right before the
    # signal arrived, so the signal must not wait out that pause.
    failed = []
    sent_at = {}

    def answer(text):
        if text.startswith("Watcher restarted") and not failed:
            failed.append(True)
            return False
        sent_at.setdefault(text.splitlines()[0][:6], cli.clock())
        return True

    cli = Cli(tmp_path, phone=Phone(answer=answer))
    cli.until(ist(9, 36, 50))

    assert cli.do("run", "--hand-trading") == 130

    assert sent_at["SIGNAL"] == BREAKOUT


def test_a_telegram_service_that_raises_is_a_failed_test_message_and_shows_no_secret(tmp_path, capsys):
    def broken(text):
        raise RuntimeError(f"https://api.telegram.org/bot{SECRET}/sendMessage")

    cli = Cli(tmp_path, phone=Phone(answer=broken))

    assert cli.do("run", "--hand-trading") == 2

    assert SECRET not in capsys.readouterr().out and cli.wing.decisions() == []


def test_run_without_the_flag_is_dry_run(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.sleep = interrupt

    assert cli.do("run") == 130

    out = capsys.readouterr().out
    assert out.startswith("=== DRY RUN, do not trade ===") and "HAND TRADING" not in out
    assert cli.phone.texts == []  # a dry run sends nothing, even with Telegram configured
    assert [signal.dry_run for signal in cli.wing.signals()] == [True, True]


def test_the_hand_trading_flag_cannot_be_abbreviated(tmp_path):
    cli = Cli(tmp_path)

    with pytest.raises(SystemExit) as stopped:
        cli.do("run", "--hand")

    assert stopped.value.code == 2 and cli.phone.texts == []


def test_hand_trading_publishes_to_the_phone_after_a_fresh_test_message(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.sleep = interrupt

    assert cli.do("run", "--hand-trading") == 130

    assert [signal.dry_run for signal in cli.wing.signals()] == [False, False]
    heads = cli.phone.heads()
    assert heads[0] == heads[2] and is_test_message(heads[0])  # at the start, and right before publishing
    assert heads[1] == "Watcher restarted. Nothing is open." and heads[3].startswith(f"SIGNAL {ID}")
    assert len(heads) == 4
    assert "place your own stop order with the broker at 91.35" in cli.phone.texts[3]
    out = capsys.readouterr().out
    assert "=== HAND TRADING: real money, you place every order ===" in out
    assert "place your own stop order with the broker" in out.split("Watcher restarted")[0]
    assert "DRY RUN" not in out
    assert out.count(f"SIGNAL {ID}") == 1 and out.count("limit 140.55") == 1
    assert "Nothing is watching now" in out


def test_a_failed_test_message_right_before_publishing_blocks_the_signal(tmp_path, capsys):
    # Telegram works at the start, then stops: the notifier still reads healthy from the last message.
    phone = Phone()
    phone.answer = lambda text: len(phone.texts) <= 2
    cli = Cli(tmp_path, phone=phone)
    cli.sleep = interrupt

    assert cli.do("run", "--hand-trading") == 130

    (made, _) = cli.wing.signals()
    assert (made.kind, cli.wing.decisions()[0].reason) == ("blocked", "alerts_unavailable")
    assert not any(text.startswith("SIGNAL") for text in phone.texts)
    assert "Blocked, do not buy: alerts_unavailable" in capsys.readouterr().out


def test_a_signal_sent_again_is_not_printed_in_full_again(tmp_path, capsys):
    cli = Cli(tmp_path, phone=Phone(answer=lambda text: not text.startswith("SIGNAL")))
    cli.until(ist(9, 37, 20))

    assert cli.do("run", "--hand-trading") == 130

    assert sum(text.startswith("SIGNAL") for text in cli.phone.texts) >= 3
    out = capsys.readouterr().out
    assert out.count("limit 140.55") == 1 and "ALERT NOT DELIVERED" in out
    assert f"SIGNAL {ID}: trying your phone again" in out


def test_hand_trading_says_what_blocks_new_signals_when_it_starts(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.wing.kill_flag.write_text("")
    cli.add(state="expired")
    cli.wing.store.add_report(ID, "took", 140.0, ist(9, 37))
    cli.sleep = interrupt

    assert cli.do("run", "--hand-trading") == 130

    out = capsys.readouterr().out
    assert "Kill switch is on" in out
    assert f"You reported taking {ID} and have not reported closing it" in out
    assert f"report: closed {ID} PRICE" in out and "earlier day" not in out


def test_an_earlier_days_open_position_is_named_with_how_to_close_it(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add("20261126-1000-01", created_at=ist(10, 0, day=26), state="expired")
    cli.wing.store.add_report("20261126-1000-01", "took", 140.0, ist(10, 1, day=26))
    cli.sleep = interrupt

    assert cli.do("run", "--hand-trading") == 130

    out = capsys.readouterr().out
    assert "report: closed 20261126-1000-01 PRICE" in out and "earlier day" in out
    assert "nothing watches it" in out
    assert cli.wing.decisions()[0].reason == "owner_position_open"


# --- starting -----------------------------------------------------------------------------------------------------


def settings_with(**changed) -> SimpleNamespace:
    values = dict(GROWW_API_KEY=SecretStr("groww-key-value"), GROWW_TOTP_SECRET=SecretStr("JBSWY3DPEHPK3PXP"),
                  TELEGRAM_BOT_TOKEN="123:token-value", TELEGRAM_CHAT_ID="987654")
    values.update(changed)
    return SimpleNamespace(**values)


@pytest.fixture
def data_in_tmp(tmp_path, monkeypatch):
    """``build_deps`` with every file it makes moved under ``tmp_path``."""
    folder = tmp_path / "signals"
    monkeypatch.setattr(command, "DATA_DIR", folder)
    monkeypatch.setattr(command, "STORE_PATH", folder / "signals.db")
    monkeypatch.setattr(command, "KILL_FLAG_PATH", folder / "kill.flag")
    monkeypatch.setattr(command, "LOCK_PATH", folder / "run.lock")
    return folder


@pytest.mark.parametrize("missing", [
    {"GROWW_API_KEY": None},
    {"GROWW_TOTP_SECRET": None},
    {"GROWW_TOTP_SECRET": SecretStr("  ")},
])
@pytest.mark.parametrize("arguments", [["record"], ["run"], ["run", "--hand-trading"]])
def test_missing_groww_keys_exit_2_without_printing_anything_secret(
    monkeypatch, capsys, data_in_tmp, missing, arguments,
):
    import app.config

    monkeypatch.setattr(app.config, "settings", settings_with(**missing))

    assert command.main(arguments) == 2

    out = capsys.readouterr().out
    assert "GROWW_API_KEY" in out and "GROWW_TOTP_SECRET" in out and len(out.splitlines()) == 1
    for secret in ("groww-key-value", "JBSWY3DPEHPK3PXP", "token-value", "987654"):
        assert secret not in out
    assert not data_in_tmp.exists()


@pytest.mark.parametrize("telegram, configured", [
    ({}, True),
    ({"TELEGRAM_BOT_TOKEN": None}, False),
    ({"TELEGRAM_CHAT_ID": ""}, False),
])
def test_the_real_dependencies_take_telegram_only_with_both_settings(
    monkeypatch, data_in_tmp, telegram, configured,
):
    import app.config

    monkeypatch.setattr(app.config, "settings", settings_with(**telegram))

    deps = command.build_deps()

    assert isinstance(deps.alerts, TelegramAlertService) if configured else deps.alerts is None
    assert (deps.kill_flag, deps.run_lock) == (data_in_tmp / "kill.flag", data_in_tmp / "run.lock")


def test_the_lock_is_found_from_the_package(real_paths):
    assert real_paths["LOCK_PATH"] == BACKEND / "data" / "signals" / "run.lock"


def test_the_help_names_every_command():
    done = subprocess.run([sys.executable, "-m", "app.signals", "--help"], cwd=BACKEND, capture_output=True,
                          text=True)

    assert done.returncode == 0
    for name in ("record", "run", "test-alert", "status", "took", "skipped", "closed", "stop", "resume"):
        assert name in done.stdout


def test_a_command_that_fails_exits_2_and_shows_only_the_type(tmp_path, monkeypatch, capsys):
    cli = Cli(tmp_path)
    cli.add()

    def broken(*args, **kwargs):
        raise OSError(SECRET)

    monkeypatch.setattr(cli.wing.store, "add_report", broken)

    assert cli.do("took", ID, "140.55") == 2

    out = capsys.readouterr().out
    assert "OSError" in out and "Recorded" not in out and SECRET not in out


# --- the lock -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("held", ["4321 record", "4321 run", "4321 run --hand-trading"])
@pytest.mark.parametrize("arguments", [["record"], ["run"], ["run", "--hand-trading"]])
def test_a_second_run_or_record_is_refused(tmp_path, capsys, held, arguments):
    cli = Cli(tmp_path)
    cli.lock.write_text(held)

    assert cli.do(*arguments) == 2

    out = capsys.readouterr().out
    assert "PID 4321" in out and held.split(" ", 1)[1] in out and str(cli.lock) in out
    assert cli.lock.read_text() == held  # another process's lock stays
    assert cli.phone.texts == [] and cli.wing.decisions() == [] and cli.slept == []


@pytest.mark.parametrize("content", ["", "not a lock"])
def test_a_lock_that_cannot_be_understood_still_refuses(tmp_path, capsys, content):
    cli = Cli(tmp_path)
    cli.lock.write_text(content)

    assert cli.do("run") == 2

    assert "unknown PID" in capsys.readouterr().out and cli.lock.read_text() == content


@pytest.mark.parametrize("arguments, doing", [
    (["record"], "record"), (["run"], "run"), (["run", "--hand-trading"], "run --hand-trading"),
])
@pytest.mark.parametrize("ending", ["close", "interrupt", "failure"])
def test_the_lock_is_held_while_working_and_removed_on_the_way_out(tmp_path, arguments, doing, ending):
    cli = Cli(tmp_path, ist(15, 29), quiet)
    held = []

    def sleep(seconds):
        held.append(cli.lock.read_text())
        if ending == "interrupt":
            raise KeyboardInterrupt
        if ending == "failure":
            raise RuntimeError("boom")
        Dry.sleep(cli, seconds)

    cli.sleep = sleep

    assert cli.do(*arguments) == {"close": 0, "interrupt": 130, "failure": 2}[ending]

    assert held[0] == f"{os.getpid()} {doing}" and not cli.lock.exists()


def test_a_lock_that_became_another_processs_is_not_removed(tmp_path):
    cli = Cli(tmp_path, ist(15, 29), quiet)

    def sleep(seconds):
        cli.lock.write_text("4321 run")  # the owner deleted it and started another
        raise KeyboardInterrupt

    cli.sleep = sleep

    assert cli.do("run") == 130
    assert cli.lock.read_text() == "4321 run"


def test_the_folder_of_the_lock_is_made(tmp_path):
    cli = Cli(tmp_path, ist(15, 30), quiet)
    cli.lock = tmp_path / "not" / "there" / "run.lock"

    assert cli.do("record") == 0 and not cli.lock.exists()


def test_the_other_commands_work_while_a_run_holds_the_lock(tmp_path):
    cli = Cli(tmp_path)
    cli.lock.write_text("4321 run --hand-trading")
    cli.add()

    assert [cli.do(*arguments) for arguments in (
        ["took", ID, "140.55"], ["closed", ID, "150"], ["status"], ["stop"], ["resume"], ["test-alert"],
    )] == [0] * 6
    cli.add("20261127-0936-03")
    assert cli.do("skipped", "20261127-0936-03") == 0
    assert cli.lock.read_text() == "4321 run --hand-trading"


# --- reporting ----------------------------------------------------------------------------------------------------


def test_took_recalculates_and_sends_owner_levels(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add(state="filled", fill_price=140.55, limit=142.0, stop=92.3, target=241.4)
    cli.lock.write_text("4321 run --hand-trading")

    assert cli.do("took", ID, "140.55") == 0

    assert cli.reports() == [("took", 140.55)]
    assert cli.phone.texts == []  # the command records only; the watcher alone sends the levels
    out = capsys.readouterr().out
    assert "Recorded" in out and "PID 4321" in out and "YOUR LEVELS" in out and "nothing is watching" in out.lower()
    assert "if you still hold it (check that your stop order has not filled)" in out
    assert "238.95" not in out
    deps = cli.deps()
    watcher = Watcher(deps.data, deps.store, notify.Notifier(cli.phone, out=lambda text: None, dry_run=False),
                      deps.clock, deps.settings, dry_run=False)
    watcher.tick()

    (levels,) = [text for text in cli.phone.texts if text.startswith("YOUR LEVELS")]
    assert "Reported buy 140.55   stop 91.35   target 238.95" in levels


@pytest.mark.parametrize("held, dry_run, why", [
    (None, False, "no run holds the lock"),
    (None, True, "no run holds the lock"),
    ("4321 record", False, "only records"),
    ("4321 run", False, "dry run"),
    ("4321 run --hand-trading", True, "hand-trading run"),
    ("garbled", False, "cannot be read"),
])
def test_took_says_clearly_when_nothing_is_watching(tmp_path, capsys, held, dry_run, why):
    cli = Cli(tmp_path)
    cli.add(dry_run=dry_run, state="filled", fill_price=140.55)
    if held:
        cli.lock.write_text(held)

    assert cli.do("took", ID, "141") == 0

    out = capsys.readouterr().out
    assert "NOTHING IS WATCHING" in out and why in out
    assert ("stop order" in out) is not dry_run  # a dry run asks for no order
    # Never an order for something that may be sold already: a stop order left waiting then would open a short.
    assert ("If you still hold it (check that your stop order has not filled)" in out) is not dry_run
    assert ("check it shows cancelled (if it shows filled, do NOT sell)" in out) is not dry_run


def test_took_of_a_dry_run_signal_says_so(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add(dry_run=True)
    cli.lock.write_text("4321 run")

    assert cli.do("took", ID, "141") == 0

    out = capsys.readouterr().out
    assert "DRY RUN, do not trade" in out and "NOTHING IS WATCHING" not in out and "stop order" not in out


def test_took_after_the_close_says_nothing_will_watch(tmp_path, capsys):
    # Only a dry run's: a hand-trading "took" is refused after the exit time.
    cli = Cli(tmp_path, ist(15, 30))
    cli.add(state="filled", fill_price=140.55, dry_run=True)
    cli.lock.write_text("4321 run")

    assert cli.do("took", ID, "141") == 0

    out = capsys.readouterr().out
    assert "NOTHING IS WATCHING" in out and "15:30 IST" in out


@pytest.mark.parametrize("state, now", [("pending", ist(9, 39, 30)), ("filled", ist(11, 0))])
def test_took_is_accepted_while_pending_and_valid_or_filled(tmp_path, state, now):
    cli = Cli(tmp_path, now)
    cli.add(state=state, fill_price=140.55 if state == "filled" else None)

    assert cli.do("took", ID, "140.55") == 0
    assert cli.reports() == [("took", 140.55)]


@pytest.mark.parametrize("state", ["pending", "filled", "expired", "exited", "unscored"])
def test_closed_is_accepted_for_a_taken_signal_whatever_the_system_says(tmp_path, capsys, state):
    cli = Cli(tmp_path, ist(15, 40))
    cli.add(state=state)
    cli.wing.store.add_report(ID, "took", 141.0, ist(9, 37))

    assert cli.do("closed", ID, "150.5") == 0

    assert cli.reports() == [("took", 141.0), ("closed", 150.5)]
    assert not cli.wing.store.owner_position_open()
    out = capsys.readouterr().out
    assert "Recorded" in out and "cancel any stop order still waiting" in out and cli.phone.texts == []


@pytest.mark.parametrize("state", ["pending", "filled"])
def test_skipped_is_recorded(tmp_path, capsys, state):
    cli = Cli(tmp_path)
    cli.add(state=state)

    assert cli.do("skipped", ID) == 0

    assert cli.reports() == [("skipped", None)] and cli.phone.texts == []
    out = capsys.readouterr().out
    assert "If a buy order for it is still waiting at the broker, cancel it." in out
    assert "If you do not hold it, cancel any stop order still waiting for it." in out


REFUSED = {
    # A hand-trading "took" is refused on its own day only after the exit time; "skipped" and a dry run's "took"
    # follow the system's record.
    "expired": (dict(state="expired"), [], ("skipped",), "expired"),
    "past its limit": (dict(state="pending", valid_until=ist(9, 36, 29)), [], ("skipped",), "expired"),
    "closed by the system": (dict(state="exited"), [], ("skipped",), "already closed"),
    "unscored": (dict(state="unscored"), [], ("skipped",), "already closed"),
    "expired, dry run": (dict(state="expired", dry_run=True), [], ("took", "skipped"), "expired"),
    "past its limit, dry run": (dict(state="pending", valid_until=ist(9, 36, 29), dry_run=True), [],
                                ("took", "skipped"), "expired"),
    "closed by the system, dry run": (dict(state="exited", dry_run=True), [], ("took", "skipped"), "already closed"),
    "past its exit time": (dict(state="filled", time_stop=ist(9, 36)), [], ("took",), "past its exit time of 09:36"),
    "past its exit time, expired": (dict(state="expired", time_stop=ist(9, 36, 30)), [], ("took",),
                                    "past its exit time"),
    "closed by report": (dict(state="filled"), [("took", 141.0), ("closed", 150.0)],
                         ("took", "skipped", "closed"), "already closed"),
    "skipped": (dict(state="filled"), [("skipped", None)], ("took", "skipped", "closed"), "already closed"),
    "taken": (dict(state="filled"), [("took", 141.0)], ("took", "skipped"), "already reported taking"),
    "blocked": (dict(kind="blocked"), [], ("took", "skipped", "closed"), "blocked"),
    "baseline": (dict(kind="baseline"), [], ("took", "skipped", "closed"), "baseline"),
    "an earlier day": (dict(created_at=ist(9, 36, day=26), state="pending", valid_until=ist(23, 0, day=27)), [],
                       ("took", "skipped", "closed"), "earlier day"),
    "an earlier day, taken": (dict(created_at=ist(9, 36, day=26), state="filled"), [("took", 141.0)],
                              ("took", "skipped"), "earlier day"),
    "an earlier day, closed": (dict(created_at=ist(9, 36, day=26), state="exited"),
                               [("took", 141.0), ("closed", 150.0)], ("took", "skipped", "closed"), "earlier day"),
    "an earlier day, blocked": (dict(created_at=ist(9, 36, day=26), kind="blocked"), [("took", 141.0)],
                                ("closed",), "blocked"),
    "an earlier day, baseline": (dict(created_at=ist(9, 36, day=26), kind="baseline"), [("took", 141.0)],
                                 ("closed",), "baseline"),
}


@pytest.mark.parametrize("name, action", [(name, action) for name, case in REFUSED.items() for action in case[2]])
def test_reports_for_unknown_expired_closed_or_blocked_signals_are_refused(tmp_path, capsys, name, action):
    changed, reported, _, why = REFUSED[name]
    cli = Cli(tmp_path)
    made = cli.add(**changed)
    for done, price in reported:
        cli.wing.store.add_report(ID, done, price, ist(9, 37))

    assert cli.do(action, ID, *([] if action == "skipped" else ["150"])) == 2

    out = capsys.readouterr().out
    assert out.startswith("Refused") and why in out and "Nothing was changed" in out and "Recorded" not in out
    assert cli.reports() == reported and cli.wing.store.signal(ID) == made and cli.phone.texts == []


@pytest.mark.parametrize("arguments", [
    ["took", "20261127-0936-09", "150"], ["skipped", "nonsense"], ["closed", "20261127-0936-09", "150"],
])
def test_an_unknown_signal_is_refused(tmp_path, capsys, arguments):
    cli = Cli(tmp_path)
    cli.add()

    assert cli.do(*arguments) == 2

    assert "no signal" in capsys.readouterr().out
    assert cli.reports() == [] and cli.reports(arguments[1]) == []


@pytest.mark.parametrize("state", ["expired", "exited", "filled"])
def test_a_refused_took_of_a_live_signal_says_what_to_do_if_it_was_bought(tmp_path, capsys, state):
    cli = Cli(tmp_path)
    cli.add(state=state, time_stop=ist(9, 36))

    assert cli.do("took", ID, "141") == 2

    out = capsys.readouterr().out
    assert "nothing here follows it" in out and "stop order at 91.35" in out and "app.signals stop" in out
    assert "do not add a second" in out and "check that your stop order has not filled" in out
    assert "cancel any order still waiting" in out


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("state", ["expired", "exited", "unscored", "filled"])
def test_an_earlier_days_open_position_can_be_closed_late(tmp_path, capsys, dry_run, state):
    cli = Cli(tmp_path)
    cli.add("20261126-1000-01", created_at=ist(10, 0, day=26), state=state, dry_run=dry_run)
    cli.wing.store.add_report("20261126-1000-01", "took", 140.0, ist(10, 1, day=26))
    assert cli.wing.store.owner_position_open(dry_run)

    assert cli.do("closed", "20261126-1000-01", "150") == 0

    out = capsys.readouterr().out
    assert "Recorded late: closed 20261126-1000-01" in out and "2026-11-26" in out
    assert ("cancel any stop order still waiting" in out) is not dry_run
    assert cli.reports("20261126-1000-01") == [("took", 140.0), ("closed", 150.0)]
    assert cli.wing.store.reports("20261126-1000-01")[-1].at == BREAKOUT
    assert not cli.wing.store.owner_position_open() and cli.phone.texts == []


def test_after_a_late_close_signals_are_published_again(tmp_path):
    cli = Cli(tmp_path)
    cli.wing.dry_run = False
    cli.add("20261126-1000-01", created_at=ist(10, 0, day=26), state="unscored")
    cli.wing.store.add_report("20261126-1000-01", "took", 140.0, ist(10, 1, day=26))

    cli.do("closed", "20261126-1000-01", "150")

    assert cli.wing.cycle().status == "published"


def test_a_report_on_the_day_itself_is_not_called_late(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add(state="filled")
    cli.wing.store.add_report(ID, "took", 141.0, ist(9, 37))

    assert cli.do("closed", ID, "150") == 0

    assert "late" not in capsys.readouterr().out


@pytest.mark.parametrize("action", ["took", "skipped"])
def test_another_report_on_an_earlier_days_open_position_says_how_to_close_it(tmp_path, capsys, action):
    cli = Cli(tmp_path)
    cli.add("20261126-1000-01", created_at=ist(10, 0, day=26), state="filled")
    cli.wing.store.add_report("20261126-1000-01", "took", 140.0, ist(10, 1, day=26))

    assert cli.do(action, "20261126-1000-01", *(["150"] if action == "took" else [])) == 2

    assert "closed 20261126-1000-01 PRICE" in capsys.readouterr().out and cli.wing.store.owner_position_open()


# The signal's limit is 140.55 unless given: "took" from 0.5 to 1.5 times it, "closed" up to 10 times it.
@pytest.mark.parametrize("action, limit, price", [
    ("took", 140.55, "70.28"), ("took", 140.55, "140.55"), ("took", 140.55, "210.82"),
    ("took", 140.55, "70.275"), ("took", 140.55, "210.825"),
    ("took", 100.0, "50"), ("took", 100.0, "150"),
    ("closed", 140.55, "0.05"), ("closed", 140.55, "1405.50"), ("closed", 100.0, "1000"),
])
def test_a_price_within_the_range_of_the_limit_is_recorded(tmp_path, action, limit, price):
    cli = Cli(tmp_path)
    cli.add(state="filled", limit=limit)
    if action == "closed":
        cli.wing.store.add_report(ID, "took", limit, ist(9, 37))

    assert cli.do(action, ID, price) == 0

    assert cli.reports()[-1] == (action, float(price))


@pytest.mark.parametrize("action, limit, price, allowed", [
    ("took", 140.55, "14055", "from 70.28 to 210.82"),  # the point left out of 140.55
    ("took", 140.55, "14.055", "from 70.28 to 210.82"),
    ("took", 140.55, "70.27", "from 70.28 to 210.82"),
    ("took", 140.55, "210.83", "from 70.28 to 210.82"),
    ("took", 100.0, "49.99", "from 50.00 to 150.00"),
    ("took", 100.0, "150.01", "from 50.00 to 150.00"),
    ("closed", 140.55, "14055", "above 0 and at most 1405.50"),
    ("closed", 140.55, "1405.51", "above 0 and at most 1405.50"),
    ("closed", 100.0, "1000.01", "above 0 and at most 1000.00"),
    ("closed", 100.0, "1e308", "above 0 and at most 1000.00"),
])
def test_a_price_far_from_the_limit_is_refused_with_the_allowed_range(
    tmp_path, capsys, action, limit, price, allowed,
):
    cli = Cli(tmp_path)
    made = cli.add(state="filled", limit=limit)
    before = []
    if action == "closed":
        cli.wing.store.add_report(ID, "took", limit, ist(9, 37))
        before = [("took", limit)]

    assert cli.do(action, ID, price) == 2

    out = capsys.readouterr().out
    assert out.startswith("Refused") and allowed in out and f"limit of {limit:.2f}" in out
    assert price in out and "Nothing was changed" in out
    assert cli.reports() == before and cli.wing.store.signal(ID) == made and cli.phone.texts == []


def test_a_late_close_is_held_to_the_same_range(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add("20261126-1000-01", created_at=ist(10, 0, day=26), state="unscored")
    cli.wing.store.add_report("20261126-1000-01", "took", 140.0, ist(10, 1, day=26))

    assert cli.do("closed", "20261126-1000-01", "14055") == 2

    assert "at most 1405.50" in capsys.readouterr().out and cli.wing.store.owner_position_open()


@pytest.mark.parametrize("price", ["0", "0.0", "-5", "-0.05", "nan", "inf", "Infinity", "1e999", "abc", "1,40", "",
                                   "140.55x"])
@pytest.mark.parametrize("action", ["took", "closed"])
def test_zero_negative_or_text_price_is_refused(tmp_path, capsys, action, price):
    cli = Cli(tmp_path)
    cli.add(state="filled")
    before = []
    if action == "closed":
        cli.wing.store.add_report(ID, "took", 141.0, ist(9, 37))
        before = [("took", 141.0)]

    assert cli.do(action, ID, price) == 2

    out = capsys.readouterr().out
    assert "price must be a number above 0" in out and "Nothing was changed" in out
    assert cli.reports() == before


def test_a_price_argparse_cannot_take_also_exits_2(tmp_path):
    cli = Cli(tmp_path)
    cli.add()

    with pytest.raises(SystemExit) as stopped:
        cli.do("took", ID, "-inf")

    assert stopped.value.code == 2 and cli.reports() == []


def test_closed_without_took_is_refused(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add(state="filled")

    assert cli.do("closed", ID, "150") == 2

    out = capsys.readouterr().out
    assert "have not reported taking" in out and "Nothing was changed" in out and cli.reports() == []
    assert f"took {ID} PRICE" in out


@pytest.mark.parametrize("changed", [
    dict(state="expired", dry_run=True), dict(state="exited", dry_run=True), dict(state="unscored", dry_run=True),
    dict(state="filled", time_stop=ist(9, 36)),
])
def test_closed_without_took_does_not_ask_for_a_report_that_would_be_refused(tmp_path, capsys, changed):
    cli = Cli(tmp_path)
    cli.add(**changed)

    assert cli.do("closed", ID, "150") == 2

    out = capsys.readouterr().out
    assert "have not reported taking" in out and f"took {ID} PRICE" not in out
    assert "can no longer be reported as taken" in out


@pytest.mark.parametrize("state", ["expired", "exited", "unscored"])
def test_closed_without_took_asks_for_took_while_a_hand_trading_took_is_still_accepted(tmp_path, capsys, state):
    cli = Cli(tmp_path)
    cli.add(state=state)

    assert cli.do("closed", ID, "150") == 2

    assert f"took {ID} PRICE" in capsys.readouterr().out


@pytest.mark.parametrize("changed", [
    dict(state="pending"), dict(state="pending", valid_until=ist(9, 36, 29)), dict(state="filled"),
    dict(state="exited"), dict(state="expired"), dict(state="unscored"),
])
def test_a_hand_trading_took_is_accepted_on_its_day_before_the_exit_time_whatever_the_system_says(
    tmp_path, capsys, changed,
):
    cli = Cli(tmp_path)
    made = cli.add(**changed)
    cli.lock.write_text("4321 run --hand-trading")

    assert cli.do("took", ID, "141") == 0

    assert cli.reports() == [("took", 141.0)] and cli.wing.store.signal(ID) == made
    assert "YOUR LEVELS" in capsys.readouterr().out
    # A real position blocks every new signal until it is reported closed.
    cli.wing.dry_run = False
    cli.wing.move(ist(9, 41, 30), closes=(UP, DOWN), index_price=25600.0)
    assert cli.wing.store.owner_position_open(False)
    assert cli.wing.cycle().reason in ("owner_position_open", "signal_open")  # an open system record blocks first


def test_a_hand_trading_took_one_second_before_the_exit_time_is_accepted(tmp_path):
    cli = Cli(tmp_path, ist(15, 9, 59))
    cli.add(state="exited")

    assert cli.do("took", ID, "141") == 0


def test_a_report_is_made_at_the_time_of_the_command(tmp_path):
    cli = Cli(tmp_path)
    cli.add()

    assert cli.do("took", ID, " 140.55 ") == 0

    (report,) = cli.wing.store.reports(ID)
    assert (report.at, report.price) == (BREAKOUT, 140.55)


# --- stop and resume ----------------------------------------------------------------------------------------------


def test_stop_blocks_and_resume_unblocks(tmp_path, capsys):
    cli = Cli(tmp_path)

    assert cli.do("stop") == 0
    assert cli.wing.kill_flag.exists()
    stopped = cli.wing.cycle()
    assert (stopped.status, stopped.reason) == ("blocked", "kill_switch")

    assert cli.do("resume") == 0
    assert not cli.wing.kill_flag.exists()
    cli.wing.move(ist(9, 41, 30), closes=(25700.0, 25580.0), index_price=25600.0)
    assert cli.wing.cycle().reason != "kill_switch"
    out = capsys.readouterr().out
    assert "Kill switch is on" in out and "Kill switch is off" in out


def test_stop_sends_the_kill_switch_message(tmp_path, capsys):
    cli = Cli(tmp_path)

    assert cli.do("stop") == 0

    assert cli.phone.texts == [notify.msg_kill_on()]
    assert notify.msg_kill_on() in capsys.readouterr().out


def test_stop_without_telegram_still_stops_and_says_nothing_was_sent(tmp_path, capsys):
    cli = Cli(tmp_path, phone=None)

    assert cli.do("stop") == 0

    out = capsys.readouterr().out
    assert cli.wing.kill_flag.exists() and notify.msg_kill_on() in out and "not sent to your phone" in out


def test_stop_stands_when_the_message_cannot_be_delivered(tmp_path, capsys):
    cli = Cli(tmp_path, phone=Phone(answer=lambda text: False))

    assert cli.do("stop") == 0

    assert cli.wing.kill_flag.exists() and "ALERT NOT DELIVERED" in capsys.readouterr().out


def test_the_flag_is_there_before_the_message_is_sent(tmp_path):
    cli = Cli(tmp_path)
    seen = []
    cli.phone.answer = lambda text: seen.append(cli.wing.kill_flag.exists()) or True

    cli.do("stop")

    assert seen == [True]


def test_stop_twice_and_resume_twice_are_fine(tmp_path, capsys):
    cli = Cli(tmp_path)

    assert [cli.do("stop"), cli.do("stop"), cli.do("resume"), cli.do("resume")] == [0, 0, 0, 0]
    assert "was not on" in capsys.readouterr().out


def test_a_stop_that_cannot_be_made_says_signals_are_not_stopped(tmp_path, capsys):
    cli = Cli(tmp_path)
    (tmp_path / "a-file").write_text("")
    cli.wing.kill_flag = tmp_path / "a-file" / "kill.flag"

    deps = cli.deps()

    # The cycle cannot look at it either, but a stop that was not written must never be reported as made.
    assert command.main(["stop"], deps_factory=lambda: deps) == 2
    out = capsys.readouterr().out
    assert "NOT stopped" in out and cli.phone.texts == []


@pytest.mark.parametrize("error", [command.SetupError("set GROWW_API_KEY and GROWW_TOTP_SECRET"),
                                   RuntimeError(f"settings broken {SECRET}")])
def test_stop_works_when_the_settings_or_keys_cannot_load(tmp_path, monkeypatch, capsys, error):
    def cannot_load():
        raise error

    assert command.main(["stop"], deps_factory=cannot_load) == 0

    out = capsys.readouterr().out
    assert command.KILL_FLAG_PATH.exists() and notify.msg_kill_on() in out
    assert "not sent to your phone" in out and SECRET not in out


def test_stop_makes_the_flag_before_the_settings_are_loaded(tmp_path):
    seen = []

    def deps():
        seen.append(command.KILL_FLAG_PATH.exists())
        return Cli(tmp_path).deps()

    assert command.main(["stop"], deps_factory=deps) == 0
    assert seen == [True]


def test_a_flag_that_cannot_be_made_at_the_package_path_says_not_stopped_and_how_to_make_it(
    tmp_path, monkeypatch, capsys,
):
    (tmp_path / "a-file").write_text("")
    monkeypatch.setattr(command, "KILL_FLAG_PATH", tmp_path / "a-file" / "kill.flag")
    asked = []

    assert command.main(["stop"], deps_factory=lambda: asked.append(True)) == 2

    out = capsys.readouterr().out
    assert "NOT stopped" in out and f'New-Item -ItemType File "{tmp_path / "a-file" / "kill.flag"}"' in out
    assert asked == []


def test_a_resume_that_cannot_remove_the_flag_says_it_is_still_on(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.wing.kill_flag.mkdir()

    assert cli.do("resume") == 2

    assert "still on" in capsys.readouterr().out and cli.wing.kill_flag.exists()


# --- test-alert and status ----------------------------------------------------------------------------------------


def test_test_alert_sends_one_message(tmp_path, capsys):
    cli = Cli(tmp_path)

    assert cli.do("test-alert") == 0

    (text,) = cli.phone.texts
    assert is_test_message(text) and "delivered" in capsys.readouterr().out


@pytest.mark.parametrize("phone, said", [
    (None, "TELEGRAM_BOT_TOKEN"),
    (Phone(answer=lambda text: False), "ALERT NOT DELIVERED"),
])
def test_test_alert_that_does_not_arrive_exits_2(tmp_path, capsys, phone, said):
    cli = Cli(tmp_path, phone=phone)

    assert cli.do("test-alert") == 2

    assert said in capsys.readouterr().out


def test_status_shows_the_day_and_changes_nothing(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.wing.cycle()  # a published dry-run signal and its baseline
    cli.wing.move(ist(9, 37, 30))
    cli.wing.cycle()
    cli.wing.move(ist(9, 38, 30))
    cli.wing.cycle()
    cli.wing.store.add_report(ID, "took", 141.0, ist(9, 38))
    cli.clock.set(ist(9, 39))
    before = (cli.wing.signals(), cli.wing.decisions(), cli.wing.store.undelivered_alerts())

    assert cli.do("status") == 0

    out = capsys.readouterr().out
    assert "Nothing is watching: no run holds the lock" in out and "Kill switch: off" in out
    assert "Decisions today: 3 (published 1, blocked 0, no_trade 2)" in out
    assert "no_trade  already_proposed  x2" in out
    assert "09:38:30  no_trade  already_proposed" in out
    (line,) = [line for line in out.splitlines() if line.strip().startswith(ID) and "published" in line]
    for part in ("DRY RUN", CALL, "limit 140.55", "stop 91.35", "target 238.95", "pending", "took 141.00"):
        assert part in line
    assert "1 baseline record" in out
    assert f"Reported taken and not closed: {ID}" in out
    assert (cli.wing.signals(), cli.wing.decisions(), cli.wing.store.undelivered_alerts()) == before
    assert cli.phone.texts == []


@pytest.mark.parametrize("held, said", [
    ("4321 run", "dry run, PID 4321"),
    ("4321 run --hand-trading", "hand-trading run, PID 4321"),
    ("4321 record", "record, PID 4321"),
    ("???", "cannot be read"),
])
def test_status_says_what_holds_the_lock_and_whether_the_switch_is_on(tmp_path, capsys, held, said):
    cli = Cli(tmp_path, phone=None)
    cli.lock.write_text(held)
    cli.wing.kill_flag.write_text("")

    assert cli.do("status") == 0

    out = capsys.readouterr().out
    assert said in out and "Kill switch: ON" in out and "Telegram: not configured" in out
    assert "Decisions today: 0" in out


def test_status_shows_why_a_signal_was_blocked(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.wing.kill_flag.write_text("")
    cli.wing.cycle()

    cli.do("status")

    (line,) = [line for line in capsys.readouterr().out.splitlines() if line.strip().startswith(ID)]
    assert "blocked: kill_switch" in line


# --- one mode does not touch the other ----------------------------------------------------------------------------


def test_a_hand_trading_run_is_not_blocked_by_dry_run_records_and_says_nothing_of_them(tmp_path, capsys):
    cli = Cli(tmp_path)
    cli.add("20261127-0931-01", dry_run=True, state="filled", fill_price=140.55)
    cli.wing.store.add_report("20261127-0931-01", "took", 140.55, ist(9, 32))
    cli.sleep = interrupt

    assert cli.do("run", "--hand-trading") == 130

    assert cli.wing.decisions()[0].status == "published"
    assert not any("20261127-0931-01" in text for text in cli.phone.texts)
    assert "20261127-0931-01" not in capsys.readouterr().out


def test_a_dry_run_leaves_real_signals_and_their_waiting_alerts_alone(tmp_path, capsys):
    cli = Cli(tmp_path, ist(9, 50), lambda now: market(now, closes=(25660.0,)))
    made = cli.add(state="filled", fill_price=140.55)
    cli.sleep = interrupt

    assert cli.do("run") == 130

    assert cli.wing.store.signal(ID) == made and ID not in capsys.readouterr().out


# --- the score report ---------------------------------------------------------------------------------------------


def a_decision(cli: Cli, when=None) -> None:
    cli.wing.store.add_decision(when or ist(9, 36, 30), "no_trade", "no_breakout", None, cli.wing.settings.version, None)


def saved_report(day: str = "2026-11-27") -> Path:
    return command.DATA_DIR / "reports" / f"{day}.txt"


@pytest.fixture
def broken_costs(tmp_path, monkeypatch):
    path = tmp_path / "signal_costs.yaml"
    path.write_text("brokerage_per_order: 20\n", encoding="utf-8")  # the six other rates are missing
    monkeypatch.setattr(command, "COSTS_PATH", path)
    return path


def test_report_prints_the_day_and_saves_it(tmp_path, capsys):
    cli = Cli(tmp_path)
    a_decision(cli)

    assert cli.do("report", "2026-11-27") == 0

    out = capsys.readouterr().out
    assert "Signal report 2026-11-27 (NET after charges)" in out and "Decisions: 1" in out
    assert saved_report().read_text(encoding="utf-8").splitlines()[0] == "Signal report 2026-11-27 (NET after charges)"
    assert str(saved_report()) in out


def test_report_without_a_day_is_todays_india_day(tmp_path, capsys):
    cli = Cli(tmp_path, ist(10, 0))

    assert cli.do("report") == 0

    assert "Signal report 2026-11-27" in capsys.readouterr().out and saved_report().exists()


@pytest.mark.parametrize("given", ["2026-13-99", "20261127", "yesterday", "2026-1-5", "2026-11-27 "])
def test_report_refuses_a_day_that_is_not_a_date(tmp_path, capsys, given):
    cli = Cli(tmp_path)

    assert cli.do("report", given) == 2

    assert capsys.readouterr().out.splitlines() == ["Refused: DAY must be YYYY-MM-DD"]
    assert not (command.DATA_DIR / "reports").exists()


def test_report_with_a_broken_costs_file_refuses_in_one_line_naming_the_setting(tmp_path, capsys, broken_costs):
    cli = Cli(tmp_path)

    assert cli.do("report", "2026-11-27") == 2

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0].startswith("Refused:") and "stt_sell_pct" in lines[0]
    assert not (command.DATA_DIR / "reports").exists()


def test_report_without_a_costs_file_is_gross(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(command, "COSTS_PATH", tmp_path / "absent.yaml")
    cli = Cli(tmp_path)

    assert cli.do("report", "2026-11-27") == 0

    assert "(GROSS, charges not set)" in capsys.readouterr().out


def test_report_of_an_empty_store_is_short_and_not_an_error(tmp_path, capsys):
    cli = Cli(tmp_path)

    assert cli.do("report", "2026-11-27") == 0

    assert "Decisions: 0" in capsys.readouterr().out


def test_report_takes_no_lock_and_leaves_a_held_one_alone(tmp_path):
    cli = Cli(tmp_path)
    cli.lock.write_text("4321 run --hand-trading")

    assert cli.do("report", "2026-11-27") == 0
    assert cli.lock.read_text() == "4321 run --hand-trading"


def test_report_cannot_be_abbreviated_into_another_command(tmp_path):
    with pytest.raises(SystemExit):
        Cli(tmp_path).do("rep")


def test_a_run_to_the_close_prints_and_saves_the_report(tmp_path, capsys):
    cli = Cli(tmp_path, ist(15, 29), quiet)

    assert cli.do("run") == 0

    out = capsys.readouterr().out
    assert "Signal report 2026-11-27" in out and "Quotes are sampled" in out
    assert saved_report().exists()


def test_a_run_that_is_interrupted_makes_no_report(tmp_path):
    cli = Cli(tmp_path, ist(15, 29), quiet)
    cli.sleep = interrupt

    assert cli.do("run") == 130

    assert not saved_report().exists()


def test_a_run_whose_report_fails_still_ends_with_code_0(tmp_path, capsys, broken_costs):
    cli = Cli(tmp_path, ist(15, 29), quiet)

    assert cli.do("run") == 0

    out = capsys.readouterr().out
    assert "report failed:" in out and "stt_sell_pct" in out
    assert not saved_report().exists() and not cli.lock.exists()


def test_a_run_on_a_holiday_saves_no_report(tmp_path):
    cli = Cli(tmp_path, ist(10, 0, 0, 24), quiet)  # 24 November 2026 is a holiday in the fake calendar

    assert cli.do("run") == 0

    assert cli.wing.decisions() == [] and not (command.DATA_DIR / "reports").exists()
