"""The messages a person trades from by hand, and how they are sent. Telegram is a mock; nothing uses the network."""

import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.alerts import telegram
from app.alerts.telegram import TelegramAlertService
from app.signals import notify
from app.signals.notify import Notifier
from app.signals.store import Signal

BACKEND = Path(__file__).resolve().parents[2]
BANNER = "DRY RUN, do not trade"
NOT_HELD = "If you do not hold it, do NOT sell, and cancel any stop order still waiting for it."
STEPS = "cancel your stop order, check it shows cancelled (if it shows filled, do NOT sell), then sell at once."
SELL_IF_HELD = [f"If you still hold it (check that your stop order has not filled): {STEPS}", NOT_HELD]
ONLY_IF_HELD = f"and only if you still hold it (check that your stop order has not filled): {STEPS}"
OWN_FILL = ("This is based on the system's own fill, not on a price you reported. If you did not buy, do not buy or "
            "sell now: cancel any buy order or stop order still waiting for it.")
TIME_WARNING_IF_HELD = ("If you still hold it (check that your stop order has not filled): close it by 15:10 IST. "
                        "Keep your stop order until the moment you sell; then cancel it first.")
EXPIRY_NOT_FILLED = "If your order did not fill, do NOT sell, and cancel any stop order still waiting for it."
KILL_NOT_HELD = "If you no longer hold a position, do NOT sell it, and cancel any stop order still waiting for it."
TOKEN = "123456789:AAH-made_up-token-for-tests"
_REAL_CLIENT = httpx.AsyncClient


def utc(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 27, hour, minute, second, tzinfo=timezone.utc)


def signal(**changed) -> Signal:
    """A live published call: made 09:36:30 IST, valid to 09:39:30, out by 15:10."""
    values = dict(
        direction="UP", symbol="NIFTY26D0125800CE", expiry=date(2026, 12, 1), strike=25800.0, side="BUY",
        limit=140.55, stop=91.35, target=238.95, invalidation=25610.0, valid_until=utc(4, 9, 30),
        time_stop=utc(9, 40), lot_size=65, quantity=65, premium_total=9135.75, loss_at_stop=3198.0, delta=0.4,
        iv=0.12, spread_pct=0.1, reasons=("breakout",), signal_id="20261127-0936-01", kind="published",
        state="pending", dry_run=False, settings_version="v1", created_at=utc(4, 6, 30),
    )
    values.update(changed)
    return Signal(**values)


SEEN = utc(5, 32, 3)  # 11:02:03 IST: when a price was seen
PUT = dict(direction="DOWN", symbol="NIFTY26D0125600PE", strike=25600.0, invalidation=25680.0,
           signal_id="20261127-1101-03")


class FakeService:
    """Answers each delivery with the next of ``results``, then True."""

    def __init__(self, *results) -> None:
        self.results = list(results)
        self.sent: list[str] = []

    async def deliver(self, text: str) -> bool:
        self.sent.append(text)
        result = self.results.pop(0) if self.results else True
        if isinstance(result, Exception):
            raise result
        return result


def notifier(service, dry_run: bool = False):
    printed: list[str] = []
    return Notifier(service, out=printed.append, dry_run=dry_run), printed


# --- the signal ---------------------------------------------------------------------------------------------------


def test_signal_message_has_symbol_limit_stop_target_both_losses_exit_time_unproven_and_the_broker_stop_line():
    text = notify.msg_signal(signal())

    assert text.splitlines() == [
        "SIGNAL 20261127-0936-01  published 09:36:30 IST  valid until 09:39:30 IST   evidence: UNPROVEN",
        "NIFTY 01-Dec 25800 CE   BUY 1 lot (65)   limit 140.55   stop 91.35   target 238.95",
        "Symbol NIFTY26D0125800CE",
        "Full premium 9135.75 + costs   Loss at stop 3198.00 + costs   Exit by 15:10 IST   Wrong if NIFTY < 25610",
        "After you buy, place your own stop order with the broker at 91.35",
        f"When you close it, {ONLY_IF_HELD}",
    ]
    assert "place your own stop order with the broker at 91.35" in text


def test_a_put_is_a_pe_and_is_wrong_above_its_level():
    text = notify.msg_signal(signal(**PUT))

    assert "NIFTY 01-Dec 25600 PE   BUY 1 lot (65)" in text
    assert "Symbol NIFTY26D0125600PE" in text and "Wrong if NIFTY > 25680" in text


def test_call_or_put_is_read_from_the_contract_symbol():
    assert "25800 PE   BUY" in notify.msg_signal(signal(symbol="NIFTY26D0125800PE"))


def test_a_dry_run_signal_says_so_first_and_asks_for_no_stop_order():
    text = notify.msg_signal(signal(dry_run=True))

    assert text.splitlines()[0] == BANNER and "UNPROVEN" in text
    assert "stop order" not in text


@pytest.mark.parametrize("kind, last", [("blocked", "Blocked, do not buy: kill_switch"),
                                        ("baseline", "Baseline, do not buy: kill_switch")])
def test_a_signal_that_is_not_published_says_do_not_buy_and_asks_for_no_stop_order(kind, last):
    text = notify.signal_text(signal(kind=kind), "kill_switch")

    assert text.splitlines()[-1] == last and "stop order" not in text
    assert notify.msg_signal(signal(kind=kind)).splitlines()[-1] == last.split(":")[0]


# --- the other messages -------------------------------------------------------------------------------------------


def test_expired_says_not_to_buy_and_what_to_do_if_the_order_filled_unseen():
    assert notify.msg_expired(signal()).splitlines() == [
        "EXPIRED 20261127-0936-01: NIFTY26D0125800CE",
        "Do not buy. The limit of 140.55 was valid until 09:39:30 IST.",
        "If your buy order is still waiting at the broker, cancel it.",
        "If your order filled and you still hold it (check that your stop order has not filled), this system is NOT "
        "watching it: make sure a stop order at 91.35 is waiting. Place one if there is none; do not add a second.",
        f"When you close it (by 15:10 IST at the latest), {ONLY_IF_HELD}",
        EXPIRY_NOT_FILLED,
    ]


def test_limit_ended_after_a_system_fill_says_not_to_buy_now_and_that_alerts_follow_that_fill():
    assert notify.msg_limit_ended(signal()).splitlines() == [
        "LIMIT ENDED 20261127-0936-01: NIFTY26D0125800CE",
        "Do not buy now. The limit of 140.55 was valid until 09:39:30 IST.",
        "If your buy order is still waiting at the broker, cancel it.",
        "If your order filled and you still hold it (check that your stop order has not filled): make sure a stop "
        "order at 91.35 is waiting. Place one if there is none; do not add a second.",
        EXPIRY_NOT_FILLED,
        OWN_FILL,
    ]


def test_limit_ended_after_an_exit_alert_asks_for_no_stop_order_and_no_sale():
    text = notify.msg_limit_ended_after_exit(signal())

    assert text.splitlines() == [
        "LIMIT ENDED 20261127-0936-01: NIFTY26D0125800CE",
        "Do not buy now. The limit of 140.55 was valid until 09:39:30 IST.",
        "If your buy order is still waiting at the broker, cancel it.",
    ]
    assert "stop order" not in text and "sell" not in text.lower()


def test_index_lost_says_the_index_alert_cannot_be_relied_on_and_stop_and_target_are_still_watched():
    assert notify.msg_index_lost(signal()).splitlines() == [
        "INDEX DATA LOST 20261127-0936-01: NIFTY26D0125800CE",
        "NIFTY index data is lost or stale: the INDEX LEVEL alert cannot be relied on.",
        "Watch NIFTY yourself: the signal is wrong if NIFTY < 25610.",
        "Stop and target are still watched from the option's own price.",
    ]
    assert "NIFTY > 25680" in notify.msg_index_lost(signal(**PUT))


def test_index_back_names_the_signal_and_asks_to_check_nifty():
    assert notify.msg_index_back(signal()).splitlines() == [
        "INDEX DATA BACK 20261127-0936-01: NIFTY26D0125800CE",
        "NIFTY index data is back and the index level is watched again. Moves during the gap were not seen: "
        "check NIFTY now.",
    ]


def test_target_alert_in_full():
    assert notify.msg_target(signal(), 239.4, SEEN).splitlines() == [
        "TARGET reached 20261127-0936-01: NIFTY26D0125800CE",
        "Buyers are bidding 239.40 as of 11:02:03 IST. Target 238.95.",
        *SELL_IF_HELD,
    ]


def test_stop_alert_in_full():
    assert notify.msg_stop(signal(), 90.8, SEEN).splitlines() == [
        "STOP reached 20261127-0936-01: NIFTY26D0125800CE",
        "Buyers are bidding 90.80 as of 11:02:03 IST. Stop 91.35.",
        *SELL_IF_HELD,
    ]


@pytest.mark.parametrize("build", [notify.msg_target, notify.msg_stop])
def test_the_owners_own_level_replaces_the_signals(build):
    text = build(signal(), 150.0, SEEN, level=149.5)

    assert "149.50" in text and "238.95" not in text and "91.35" not in text


@pytest.mark.parametrize("change, side", [({}, "<"), (PUT, ">")])
def test_invalidated_alert_in_full(change, side):
    made = signal(**change)

    assert notify.msg_invalidated(made, 25609.5, SEEN).splitlines() == [
        f"INDEX LEVEL broken {made.signal_id}: {made.symbol}",
        f"NIFTY was 25609.50 as of 11:02:03 IST. The signal is wrong if NIFTY {side} {made.invalidation:.0f}.",
        *SELL_IF_HELD,
    ]


@pytest.mark.parametrize("system_fill", [False, True])
def test_time_warning_in_full(system_fill):
    text = notify.msg_time_warning(signal(), system_fill=system_fill)

    assert text.splitlines() == [
        "TIME WARNING 20261127-0936-01: NIFTY26D0125800CE is still open.",
        TIME_WARNING_IF_HELD,
        NOT_HELD,
        *([OWN_FILL] if system_fill else []),
    ]
    assert "sell at once" not in text  # a warning: the stop order stays until the sale


def test_time_exit_alert_in_full_with_the_price_if_there_is_one():
    head = [
        "TIME EXIT 20261127-0936-01: NIFTY26D0125800CE",
        "The exit time, 15:10 IST, has come.",
    ]

    assert notify.msg_time_exit(signal(), 120.0, utc(9, 40, 2)).splitlines() == [
        *head, "Buyers are bidding 120.00 as of 15:10:02 IST.", *SELL_IF_HELD]
    assert notify.msg_time_exit(signal()).splitlines() == [*head, "There is no usable price.", *SELL_IF_HELD]


@pytest.mark.parametrize("price, at", [(120.0, None), (None, SEEN)])
def test_a_price_is_never_shown_without_its_time(price, at):
    text = notify.msg_time_exit(signal(), price, at)

    assert "There is no usable price." in text and "120.00" not in text


EXIT_ALERTS = [
    lambda s, **kw: notify.msg_target(s, 240.0, SEEN, **kw),
    lambda s, **kw: notify.msg_stop(s, 90.0, SEEN, **kw),
    lambda s, **kw: notify.msg_invalidated(s, 25600.0, SEEN, **kw),
    lambda s, **kw: notify.msg_time_exit(s, 120.0, SEEN, **kw),
    lambda s, **kw: notify.msg_time_exit(s, **kw),
]


@pytest.mark.parametrize("make", EXIT_ALERTS)
@pytest.mark.parametrize("system_fill", [False, True])
def test_an_exit_alert_tells_only_a_holder_to_sell(make, system_fill):
    text = make(signal(), system_fill=system_fill)

    assert text.splitlines()[-2 - system_fill:] == SELL_IF_HELD + ([OWN_FILL] if system_fill else [])
    rest = text
    for line in (*SELL_IF_HELD, OWN_FILL):
        rest = rest.replace(line, "")
    # No other line tells the owner to sell, and none puts selling before cancelling the stop order.
    assert "sell" not in rest.lower() and "Once you have sold" not in text and "Best buy" not in text


def test_data_lost_says_to_manage_the_position_yourself():
    assert notify.msg_data_lost(signal()).splitlines() == [
        "DATA LOST 20261127-0936-01: NIFTY26D0125800CE",
        "Price data is lost or stale: manage this position yourself.",
        "No stop, target or index alert can be relied on until data is back. Check your stop order at the broker.",
        f"If you close it, {ONLY_IF_HELD}",
        NOT_HELD,
    ]


def test_data_back_names_the_signal():
    text = notify.msg_data_back(signal())

    assert "20261127-0936-01" in text and "NIFTY26D0125800CE" in text and "back" in text


@pytest.mark.parametrize("build, head", [(notify.msg_watching, "Watching"), (notify.msg_restarted, "restarted")])
def test_watching_and_restarted_list_the_open_ids(build, head):
    text = build([signal(), signal(**PUT)])

    assert head in text and BANNER not in text
    for part in ("20261127-0936-01", "20261127-1101-03", "NIFTY26D0125800CE", "NIFTY26D0125600PE"):
        assert part in text


def test_in_a_list_the_dry_run_ones_are_marked():
    lines = notify.msg_watching([signal(), signal(**PUT, dry_run=True)]).splitlines()

    [live] = [line for line in lines if "20261127-0936-01" in line]
    [dry] = [line for line in lines if "20261127-1101-03" in line]
    assert BANNER not in live and BANNER in dry


def test_a_restart_with_nothing_open_says_so():
    assert "Nothing is open" in notify.msg_restarted([])


def test_kill_switch_message():
    assert notify.msg_kill_on().splitlines() == [
        "Kill switch is on: no new signal will be published. Anything you already hold is still yours to close.",
        f"When you close it, {ONLY_IF_HELD}",
        KILL_NOT_HELD,
    ]


def test_owner_levels_give_the_reported_price_stop_and_target():
    assert notify.msg_owner_levels(signal(), 150.0, 97.5, 255.0).splitlines() == [
        "YOUR LEVELS 20261127-0936-01: NIFTY26D0125800CE",
        "Reported buy 150.00   stop 97.50   target 255.00",
        "If you still hold it (check that your stop order has not filled): set your own stop order with the broker "
        "at 97.50. If you already placed one at another price, change it; do not add a second.",
        NOT_HELD,
        f"When you close it, {ONLY_IF_HELD}",
        "Exit by 15:10 IST   Wrong if NIFTY < 25610",
    ]


def test_owner_levels_of_a_dry_run_signal_ask_for_no_stop_order():
    text = notify.msg_owner_levels(signal(dry_run=True), 150.0, 97.5, 255.0)

    assert text.startswith(BANNER) and "stop 97.50" in text and "target 255.00" in text
    assert "stop order" not in text and "sell" not in text.lower()


def every_message(made: Signal) -> list[str]:
    return [
        notify.msg_signal(made), notify.msg_expired(made), notify.msg_limit_ended(made),
        notify.msg_limit_ended_after_exit(made), notify.msg_index_lost(made), notify.msg_index_back(made),
        notify.msg_target(made, 240.0, SEEN),
        notify.msg_stop(made, 90.0, SEEN), notify.msg_invalidated(made, 25600.0, SEEN), notify.msg_time_warning(made),
        notify.msg_time_exit(made), notify.msg_data_lost(made), notify.msg_data_back(made),
        notify.msg_owner_levels(made, 150.0, 97.5, 255.0),
    ]


def test_every_message_about_a_dry_run_signal_starts_with_the_banner_once():
    for text in every_message(signal(dry_run=True)):
        assert text.startswith(BANNER) and text.count(BANNER) == 1


def test_every_line_that_asks_for_a_sale_depends_on_still_holding():
    made = signal()
    texts = every_message(made) + [
        notify.msg_time_warning(made, system_fill=True), notify.msg_watching([made]),
        notify.msg_restarted([made]), notify.msg_restarted([]), notify.msg_kill_on(),
    ]

    asking = [line for text in texts for line in text.splitlines() if "then sell" in line]
    assert asking and all("if you still hold it (check that your stop order has not filled)" in line.lower()
                          for line in asking)
    for text in texts:
        rest = text
        # The time warning's line carries the condition itself; the others forbid a sale.
        for allowed in (*asking, TIME_WARNING_IF_HELD, NOT_HELD, OWN_FILL, EXPIRY_NOT_FILLED, KILL_NOT_HELD):
            rest = rest.replace(allowed, "")
        assert "sell" not in rest.lower()


def test_no_message_about_a_live_signal_has_the_banner_and_all_are_plain_ascii():
    for text in every_message(signal()) + [notify.msg_watching([signal()]), notify.msg_kill_on()]:
        assert BANNER not in text and text.isascii()  # a Windows console prints them whatever its code page


# --- the notifier -------------------------------------------------------------------------------------------------


def test_a_delivered_message_is_printed_and_sent_as_it_is():
    service = FakeService()
    alerts, printed = notifier(service)

    assert alerts.send("hello") is True

    assert service.sent == ["hello"] and printed == ["hello"] and alerts.healthy is True


def test_dry_run_messages_say_do_not_trade_and_are_not_sent_to_telegram():
    service = FakeService()
    alerts, printed = notifier(service, dry_run=True)

    assert alerts.send("hello") is True
    assert alerts.send(notify.msg_signal(signal(dry_run=True))) is True
    assert alerts.ping() is True

    assert service.sent == [] and alerts.healthy is True
    assert len(printed) == 3
    for text in printed:
        assert text.startswith(BANNER) and text.count(BANNER) == 1
    assert printed[0] == f"{BANNER}\nhello"


def test_a_dry_run_needs_no_telegram():
    alerts, printed = notifier(None, dry_run=True)

    assert alerts.ping() is True and alerts.send("hello") is True
    assert alerts.healthy is True and not any("NOT DELIVERED" in text for text in printed)


@pytest.mark.parametrize("failure", [False, RuntimeError("made-up")])
def test_healthy_goes_false_then_true(failure):
    alerts, _ = notifier(FakeService(True, failure, False, True))
    assert alerts.healthy is True

    seen = [(alerts.send("x"), alerts.healthy) for _ in range(4)]

    assert seen == [(True, True), (False, False), (False, False), (True, True)]


def test_ping_sends_a_test_message_and_tells_whether_it_arrived():
    service = FakeService(False, True)
    alerts, _ = notifier(service)

    assert alerts.ping() is False and alerts.healthy is False
    assert alerts.ping() is True and alerts.healthy is True
    assert "test message" in service.sent[0].lower()


def test_a_failed_send_prints_loudly_to_the_console():
    alerts, printed = notifier(FakeService(False))

    assert alerts.send("hello") is False

    assert printed[0] == "hello" and len(printed) == 2
    assert printed[1].startswith("!!!") and "ALERT NOT DELIVERED" in printed[1]


def test_without_telegram_nothing_is_delivered_and_it_is_said_loudly():
    alerts, printed = notifier(None)
    assert alerts.healthy is False

    assert alerts.send("hello") is False and alerts.ping() is False

    assert alerts.healthy is False and printed[0] == "hello"
    assert "ALERT NOT DELIVERED" in printed[1] and "not configured" in printed[1]


def test_send_never_raises_and_never_prints_an_errors_text():
    alerts, printed = notifier(FakeService(RuntimeError(f"secret {TOKEN}")))

    assert alerts.send("hello") is False

    assert "RuntimeError" in printed[1] and TOKEN not in "".join(printed)


def test_a_console_that_fails_does_not_stop_the_sending():
    def broken(text):
        raise OSError("console gone")

    service = FakeService(True, False)

    alerts = Notifier(service, out=broken, dry_run=False)
    assert alerts.send("one") is True and alerts.send("two") is False
    assert service.sent == ["one", "two"]
    assert Notifier(None, out=broken, dry_run=True).send("three") is True


@pytest.mark.parametrize("first, second", [(False, True), (True, False)])
def test_each_send_answers_for_its_own_message_when_another_thread_sends_meanwhile(first, second):
    # The alert sender's thread and the test message before a signal share one notifier.
    others = []

    def out(text):
        wanted = "ALERT NOT DELIVERED" if not first else "one"
        if wanted in text and not others:
            others.append(None)
            others[0] = alerts.send("two")  # comes in while "one" is being sent
    service = FakeService(first, second)  # "one" is delivered before it is printed
    alerts = Notifier(service, out=out, dry_run=False)

    assert (alerts.send("one"), others) == (first, [second])


@pytest.mark.parametrize("arrives", [True, False])
def test_a_message_reaches_the_phone_before_it_is_printed(arrives):
    # A console that blocks (a text selection in a Windows console) must not keep a message from the phone.
    service = FakeService(arrives)
    seen_when_printed = []
    alerts = Notifier(service, out=lambda text: seen_when_printed.append(list(service.sent)), dry_run=False)

    assert alerts.send("hello") is arrives

    assert seen_when_printed[0] == ["hello"]


def test_the_console_is_the_default_output(capsys):
    Notifier(None, dry_run=True).send("hello")

    assert capsys.readouterr().out == f"{BANNER}\nhello\n"


def test_through_the_real_service_the_text_is_escaped_and_the_token_stays_out_of_the_console(monkeypatch):
    posted, statuses = [], iter([200, 401, 401, 401])

    def handler(request):
        posted.append(request)
        return httpx.Response(next(statuses))

    monkeypatch.setattr(telegram.httpx, "AsyncClient",
                        lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(telegram.asyncio, "sleep", AsyncMock())
    alerts, printed = notifier(TelegramAlertService(TOKEN, "42"))

    assert alerts.send(notify.msg_signal(signal())) is True
    assert alerts.send(notify.msg_kill_on()) is False

    assert "NIFTY &lt; 25610" in json.loads(posted[0].content)["text"]
    assert TOKEN not in "".join(printed) and len(posted) == 4


def test_importing_the_notifier_does_not_load_the_app_config():
    code = "import sys, app.signals.notify; sys.exit('app.config' in sys.modules)"

    assert subprocess.run([sys.executable, "-c", code], cwd=BACKEND).returncode == 0
