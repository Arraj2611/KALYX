"""What the owner is told, and how it reaches them. A person trades by hand from these texts.

The ``msg_`` functions only write text: times are India time, the characters are plain ASCII for a Windows
console, and a text about a dry-run signal starts by saying not to trade it. ``Notifier`` prints a text and sends it
to the phone.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.alerts.telegram import TelegramAlertService
from app.signals.store import Signal

logger = logging.getLogger(__name__)

DRY_RUN = "DRY RUN, do not trade"

_IST = ZoneInfo("Asia/Kolkata")
_OWN_FILL = "This is based on the system's own fill, not on a price you reported."
_CANCEL_STOP = "Once you have sold, cancel your stop order at the broker."
_TEST_MESSAGE = "KALYX signal wing: test message. Alerts reach this chat."


class Notifier:
    """Prints every message and sends it to Telegram; a dry run only prints. ``healthy`` is false while the last
    message did not arrive, and from the start when a live run has no Telegram."""

    def __init__(
        self, service: Optional[TelegramAlertService], out: Callable[[str], None] = print, *, dry_run: bool
    ) -> None:
        self._service = service
        self._out = out
        self._dry_run = dry_run
        self.healthy = dry_run or service is not None

    def send(self, text: str) -> bool:
        """Whether the message got where it was meant to go. Never raises. A live send waits for the delivery and
        its retries."""
        if self._dry_run:
            self._print(_marked(text))
            return True
        self._print(text)
        problem = self._deliver(text)
        self.healthy = problem is None
        if problem is not None:
            self._print(f"!!! ALERT NOT DELIVERED to your phone: {problem}. Read it here on the console. !!!")
        return self.healthy

    def ping(self) -> bool:
        """Send a test message; whether it arrived."""
        return self.send(_TEST_MESSAGE)

    def _deliver(self, text: str) -> Optional[str]:
        """``None``, or why the message did not arrive."""
        if self._service is None:
            return "Telegram is not configured"
        try:
            delivered = asyncio.run(self._service.deliver(text))
        except Exception as error:  # its text could hold the token, so only its type
            return type(error).__name__
        return None if delivered else "Telegram send failed"

    def _print(self, text: str) -> None:
        try:
            self._out(text)
        except Exception as error:  # a console that fails must not stop the message going to the phone
            logger.error("console output failed: %s", type(error).__name__)


# --- the signal ---------------------------------------------------------------------------------------------------


def signal_text(signal: Signal, reason: str = "") -> str:
    """A signal as the owner reads it, on the console and on the phone. ``reason`` is the decision's: why a signal
    that was not published was held back."""
    kind = signal.symbol[-2:]
    if kind not in ("CE", "PE"):
        kind = "CE" if signal.direction == "UP" else "PE"
    lines = [
        f"SIGNAL {signal.signal_id}  {signal.kind} {india_time(signal.created_at)}  "
        f"valid until {india_time(signal.valid_until)}   evidence: {signal.evidence}",
        f"NIFTY {signal.expiry:%d-%b} {_level(signal.strike)} {kind}   "
        f"{signal.side} {signal.quantity // signal.lot_size} lot ({signal.quantity})   "
        f"limit {signal.limit:.2f}   stop {signal.stop:.2f}   target {signal.target:.2f}",
        f"Symbol {signal.symbol}",
        f"Full premium {signal.premium_total:.2f} + costs   Loss at stop {signal.loss_at_stop:.2f} + costs   "
        f"Exit by {_exit_time(signal)}   Wrong if NIFTY {_wrong_side(signal)} {_level(signal.invalidation)}",
    ]
    if signal.kind != "published":
        held_back = f"{signal.kind.capitalize()}, do not buy"
        lines.append(f"{held_back}: {reason}" if reason else held_back)
    elif not signal.dry_run:
        lines.append(f"After you buy, place your own stop order with the broker at {signal.stop:.2f}")
    return _about(signal, *lines)


def msg_signal(sig: Signal) -> str:
    return signal_text(sig)


# --- what happens afterwards --------------------------------------------------------------------------------------
#
# ``system_fill`` says the alert follows the price the system took for itself, because the owner reported none.
# ``level`` is the owner's own stop or target, where it replaces the signal's.


def msg_expired(sig: Signal) -> str:
    return _about(
        sig,
        f"EXPIRED {sig.signal_id}: {sig.symbol}",
        f"Do not buy. The limit of {sig.limit:.2f} was valid until {india_time(sig.valid_until)} IST.",
        "If your buy order is still waiting at the broker, cancel it.",
    )


def msg_target(sig: Signal, price: float, *, level: Optional[float] = None, system_fill: bool = False) -> str:
    target = sig.target if level is None else level
    return _about(
        sig,
        f"TARGET reached {sig.signal_id}: {sig.symbol}",
        f"Best buy price {price:.2f}, target {target:.2f}. Sell now.",
        _CANCEL_STOP,
        *_basis(system_fill),
    )


def msg_stop(sig: Signal, price: float, *, level: Optional[float] = None, system_fill: bool = False) -> str:
    stop = sig.stop if level is None else level
    return _about(
        sig,
        f"STOP reached {sig.signal_id}: {sig.symbol}",
        f"Best buy price {price:.2f}, stop {stop:.2f}.",
        # Selling again after the broker's stop order has sold would leave the owner short.
        "Check at the broker that your stop order has filled. If it has not, cancel it and sell now.",
        *_basis(system_fill),
    )


def msg_invalidated(sig: Signal, index: float, *, system_fill: bool = False) -> str:
    return _about(
        sig,
        f"INDEX LEVEL broken {sig.signal_id}: {sig.symbol}",
        f"NIFTY is at {_level(index)}. The signal is wrong if NIFTY {_wrong_side(sig)} {_level(sig.invalidation)}. "
        "Sell now.",
        _CANCEL_STOP,
        *_basis(system_fill),
    )


def msg_time_warning(sig: Signal, *, system_fill: bool = False) -> str:
    return _about(
        sig,
        f"TIME WARNING {sig.signal_id}: {sig.symbol} is still open.",
        f"It must be closed by {_exit_time(sig)} IST.",
        *_basis(system_fill),
    )


def msg_time_exit(sig: Signal, price: Optional[float] = None, *, system_fill: bool = False) -> str:
    """``price`` is the best buy price, or ``None`` when there is no usable one."""
    seen = "There is no usable price." if price is None else f"Best buy price {price:.2f}."
    return _about(
        sig,
        f"TIME EXIT {sig.signal_id}: {sig.symbol}",
        f"The exit time, {_exit_time(sig)} IST, has come. Sell now. {seen}",
        _CANCEL_STOP,
        *_basis(system_fill),
    )


def msg_data_lost(sig: Signal) -> str:
    return _about(
        sig,
        f"DATA LOST {sig.signal_id}: {sig.symbol}",
        "Price data is lost or stale: manage this position yourself.",
        "No stop, target or index alert can be relied on until data is back. Check your stop order at the broker.",
    )


def msg_data_back(sig: Signal) -> str:
    return _about(
        sig,
        f"DATA BACK {sig.signal_id}: {sig.symbol}",
        "Price data is back and it is being watched again. Moves during the gap were not seen: check the price now.",
    )


def msg_restarted(sigs: Sequence[Signal]) -> str:
    if not sigs:
        return "Watcher restarted. Nothing is open."
    return "\n".join([
        "Watcher restarted. Nothing was watched while it was down: check prices and your stop orders.",
        "Watching again:",
        *_listed(sigs),
    ])


def msg_watching(sigs: Sequence[Signal]) -> str:
    return "\n".join(["Watching:", *_listed(sigs)])


def msg_kill_on() -> str:
    return "Kill switch is on: no new signal will be published. Anything already open is still yours to close."


def msg_owner_levels(sig: Signal, price: float, stop: float, target: float) -> str:
    """The levels worked out from the price the owner reported paying."""
    return _about(
        sig,
        f"YOUR LEVELS {sig.signal_id}: {sig.symbol}",
        f"Reported buy {price:.2f}   stop {stop:.2f}   target {target:.2f}",
        f"Set your own stop order with the broker at {stop:.2f}. If you already placed one at another price, "
        "change it; do not add a second.",
        f"Exit by {_exit_time(sig)} IST   Wrong if NIFTY {_wrong_side(sig)} {_level(sig.invalidation)}",
    )


# --- parts --------------------------------------------------------------------------------------------------------


def india_time(moment: datetime) -> str:
    return f"{moment.astimezone(_IST):%H:%M:%S}"


def _exit_time(sig: Signal) -> str:
    return f"{sig.time_stop.astimezone(_IST):%H:%M}"


def _wrong_side(sig: Signal) -> str:
    return "<" if sig.direction == "UP" else ">"


def _level(value: float) -> str:
    """A strike or an index level: without decimals when it has none."""
    return f"{value:.2f}".removesuffix(".00")


def _about(sig: Signal, *lines: str) -> str:
    text = "\n".join(lines)
    return _marked(text) if sig.dry_run else text


def _marked(text: str) -> str:
    return text if text.startswith(DRY_RUN) else f"{DRY_RUN}\n{text}"


def _basis(system_fill: bool) -> tuple[str, ...]:
    return (_OWN_FILL,) if system_fill else ()


def _listed(sigs: Sequence[Signal]) -> list[str]:
    """One line a signal. No levels: the owner's may differ from the signal's."""
    return [f"{sig.signal_id}  {sig.symbol}" + (f"  ({DRY_RUN})" if sig.dry_run else "") for sig in sigs]
