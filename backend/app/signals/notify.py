"""What the owner is told, and how it reaches them. A person trades by hand from these texts.

The ``msg_`` functions only write text: times are India time, the characters are plain ASCII for a Windows
console, and a text about a dry-run signal starts by saying not to trade it. ``Notifier`` sends a text to the phone,
then prints it.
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
_OWN_FILL = (
    "This is based on the system's own fill, not on a price you reported. If you did not buy, do not buy or sell now: "
    "cancel any buy order or stop order still waiting for it."
)

# What a text about selling is made from. The owner may hold nothing (never bought, or the stop order already sold),
# and selling an option that is not held opens a short position with an open-ended loss. A stop order left waiting
# after the option is gone does the same, and one that fills while it is being cancelled has already sold.
_STILL_HOLD = "still hold it (check that your stop order has not filled)"
_CANCEL_THEN_SELL = (
    "cancel your stop order, check it shows cancelled (if it shows filled, do NOT sell), then sell at once."
)
_SELL_IF_HELD = f"If you {_STILL_HOLD}: {_CANCEL_THEN_SELL}"
_ONLY_IF_HELD = f"and only if you {_STILL_HOLD}: {_CANCEL_THEN_SELL}"  # follows "When you close it, "
_AND_CANCEL = "and cancel any stop order still waiting for it."  # follows "do NOT sell, "
_NOT_HELD = f"If you do not hold it, do NOT sell, {_AND_CANCEL}"
_TEST_MESSAGE = "KALYX signal wing: test message. Alerts reach this chat."


class Notifier:
    """Sends every message to Telegram, then prints it; a dry run only prints. ``healthy`` is false while the last
    message did not arrive, and from the start when a live run has no Telegram. Two threads may send at once: each
    is answered for its own message."""

    def __init__(
        self, service: Optional[TelegramAlertService], out: Callable[[str], None] = print, *, dry_run: bool
    ) -> None:
        self._service = service
        self._out = out
        self._dry_run = dry_run
        self.healthy = dry_run or service is not None

    def send(self, text: str) -> bool:
        """Whether the message got where it was meant to go. Never raises. A live send waits for the delivery and
        its retries. It is sent to the phone before it is printed: a console that blocks (a text selection in a
        Windows console stops every write) must not keep it from the phone."""
        if self._dry_run:
            self._print(_marked(text))
            return True
        problem = self._deliver(text)
        delivered = problem is None  # the answer is this message's own: ``healthy`` is shared between threads
        self.healthy = delivered
        self._print(text)
        if not delivered:
            self._print(f"!!! ALERT NOT DELIVERED to your phone: {problem}. Read it here on the console. !!!")
        return delivered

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
        f"SIGNAL {signal.signal_id}  {signal.kind} {india_time(signal.created_at)} IST  "
        f"valid until {india_time(signal.valid_until)} IST   evidence: {signal.evidence}",
        f"NIFTY {signal.expiry:%d-%b} {_level(signal.strike)} {kind}   "
        f"{signal.side} {signal.quantity // signal.lot_size} lot ({signal.quantity})   "
        f"limit {signal.limit:.2f}   stop {signal.stop:.2f}   target {signal.target:.2f}",
        f"Symbol {signal.symbol}",
        f"Full premium {signal.premium_total:.2f} + costs   Loss at stop {signal.loss_at_stop:.2f} + costs   "
        f"Exit by {_exit_time(signal)} IST   Wrong if NIFTY {_wrong_side(signal)} {_level(signal.invalidation)}",
    ]
    if signal.kind != "published":
        held_back = f"{signal.kind.capitalize()}, do not buy"
        lines.append(f"{held_back}: {reason}" if reason else held_back)
    elif not signal.dry_run:
        lines.append(f"After you buy, place your own stop order with the broker at {signal.stop:.2f}")
        lines.append(f"When you close it, {_ONLY_IF_HELD}")
    return _about(signal, *lines)


def msg_signal(sig: Signal) -> str:
    return signal_text(sig)


# --- what happens afterwards --------------------------------------------------------------------------------------
#
# ``at`` is when the price shown was seen: a message can be read late. ``system_fill`` says the alert follows the
# price the system took for itself, because the owner reported none. ``level`` is the owner's own stop or target,
# where it replaces the signal's.


def msg_expired(sig: Signal) -> str:
    return _about(
        sig,
        f"EXPIRED {sig.signal_id}: {sig.symbol}",
        f"Do not buy. The limit of {sig.limit:.2f} was valid until {india_time(sig.valid_until)} IST.",
        "If your buy order is still waiting at the broker, cancel it.",
        # The system samples prices, so an order can fill without it seeing, and nothing watches that position.
        f"If your order filled and you {_STILL_HOLD}, this system is NOT watching it: make sure a stop order at "
        f"{sig.stop:.2f} is waiting. Place one if there is none; do not add a second.",
        f"When you close it (by {_exit_time(sig)} IST at the latest), {_ONLY_IF_HELD}",
        f"If your order did not fill, do NOT sell, {_AND_CANCEL}",
    )


def msg_limit_ended(sig: Signal) -> str:
    """The limit has ended on a signal the system itself counted as filled, and the owner reported nothing. Alerts
    go on following the system's fill, so unlike ``msg_expired`` it does not say the position is unwatched."""
    return _about(
        sig,
        f"LIMIT ENDED {sig.signal_id}: {sig.symbol}",
        f"Do not buy now. The limit of {sig.limit:.2f} was valid until {india_time(sig.valid_until)} IST.",
        "If your buy order is still waiting at the broker, cancel it.",
        f"If your order filled and you {_STILL_HOLD}: make sure a stop order at {sig.stop:.2f} is waiting. "
        "Place one if there is none; do not add a second.",
        f"If your order did not fill, do NOT sell, {_AND_CANCEL}",
        _OWN_FILL,
    )


def msg_limit_ended_after_exit(sig: Signal) -> str:
    """The limit has ended after an exit alert was already sent. That alert said what to do with a position held,
    so this one asks for no stop order and no sale: two instructions to sell could sell twice."""
    return _about(
        sig,
        f"LIMIT ENDED {sig.signal_id}: {sig.symbol}",
        f"Do not buy now. The limit of {sig.limit:.2f} was valid until {india_time(sig.valid_until)} IST.",
        "If your buy order is still waiting at the broker, cancel it.",
    )


def msg_index_lost(sig: Signal) -> str:
    """The index is missing or frozen while the option's own price still comes in."""
    return _about(
        sig,
        f"INDEX DATA LOST {sig.signal_id}: {sig.symbol}",
        "NIFTY index data is lost or stale: the INDEX LEVEL alert cannot be relied on.",
        f"Watch NIFTY yourself: the signal is wrong if NIFTY {_wrong_side(sig)} {_level(sig.invalidation)}.",
        "Stop and target are still watched from the option's own price.",
    )


def msg_index_back(sig: Signal) -> str:
    return _about(
        sig,
        f"INDEX DATA BACK {sig.signal_id}: {sig.symbol}",
        "NIFTY index data is back and the index level is watched again. Moves during the gap were not seen: "
        "check NIFTY now.",
    )


def msg_target(
    sig: Signal, price: float, at: datetime, *, level: Optional[float] = None, system_fill: bool = False
) -> str:
    target = sig.target if level is None else level
    return _about(
        sig,
        f"TARGET reached {sig.signal_id}: {sig.symbol}",
        f"{_bid(price, at)} Target {target:.2f}.",
        *_sell_if_held(system_fill),
    )


def msg_stop(
    sig: Signal, price: float, at: datetime, *, level: Optional[float] = None, system_fill: bool = False
) -> str:
    stop = sig.stop if level is None else level
    return _about(
        sig,
        f"STOP reached {sig.signal_id}: {sig.symbol}",
        f"{_bid(price, at)} Stop {stop:.2f}.",
        *_sell_if_held(system_fill),
    )


def msg_invalidated(sig: Signal, index: float, at: datetime, *, system_fill: bool = False) -> str:
    return _about(
        sig,
        f"INDEX LEVEL broken {sig.signal_id}: {sig.symbol}",
        f"NIFTY was {_level(index)} as of {india_time(at)} IST. "
        f"The signal is wrong if NIFTY {_wrong_side(sig)} {_level(sig.invalidation)}.",
        *_sell_if_held(system_fill),
    )


def msg_time_warning(sig: Signal, *, system_fill: bool = False) -> str:
    return _about(
        sig,
        f"TIME WARNING {sig.signal_id}: {sig.symbol} is still open.",
        # No sale is asked for yet, so the stop order stays: cancelling it now would leave the option unprotected.
        f"If you {_STILL_HOLD}: close it by {_exit_time(sig)} IST. "
        "Keep your stop order until the moment you sell; then cancel it first.",
        _NOT_HELD,
        *_basis(system_fill),
    )


def msg_time_exit(
    sig: Signal, price: Optional[float] = None, at: Optional[datetime] = None, *, system_fill: bool = False
) -> str:
    """``price`` is the bid and ``at`` when it was seen. Without both, the message says there is no usable price."""
    seen = "There is no usable price." if price is None or at is None else _bid(price, at)
    return _about(
        sig,
        f"TIME EXIT {sig.signal_id}: {sig.symbol}",
        f"The exit time, {_exit_time(sig)} IST, has come.",
        seen,
        *_sell_if_held(system_fill),
    )


def msg_data_lost(sig: Signal) -> str:
    return _about(
        sig,
        f"DATA LOST {sig.signal_id}: {sig.symbol}",
        "Price data is lost or stale: manage this position yourself.",
        "No stop, target or index alert can be relied on until data is back. Check your stop order at the broker.",
        f"If you close it, {_ONLY_IF_HELD}",
        _NOT_HELD,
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
    return "\n".join([
        "Kill switch is on: no new signal will be published. Anything you already hold is still yours to close.",
        f"When you close it, {_ONLY_IF_HELD}",
        f"If you no longer hold a position, do NOT sell it, {_AND_CANCEL}",
    ])


def msg_owner_levels(sig: Signal, price: float, stop: float, target: float) -> str:
    """The levels worked out from the price the owner reported paying. A dry run asks for no order."""
    orders = () if sig.dry_run else (
        f"If you {_STILL_HOLD}: set your own stop order with the broker at {stop:.2f}. If you already placed one "
        "at another price, change it; do not add a second.",
        _NOT_HELD,
        f"When you close it, {_ONLY_IF_HELD}",
    )
    return _about(
        sig,
        f"YOUR LEVELS {sig.signal_id}: {sig.symbol}",
        f"Reported buy {price:.2f}   stop {stop:.2f}   target {target:.2f}",
        *orders,
        f"Exit by {_exit_time(sig)} IST   Wrong if NIFTY {_wrong_side(sig)} {_level(sig.invalidation)}",
    )


# --- parts --------------------------------------------------------------------------------------------------------


def india_time(moment: datetime) -> str:
    return f"{moment.astimezone(_IST):%H:%M:%S}"


def _exit_time(sig: Signal) -> str:
    return f"{sig.time_stop.astimezone(_IST):%H:%M}"


def _bid(price: float, at: datetime) -> str:
    return f"Buyers are bidding {price:.2f} as of {india_time(at)} IST."


def _sell_if_held(system_fill: bool) -> tuple[str, ...]:
    """How every exit alert ends."""
    return (_SELL_IF_HELD, _NOT_HELD, *_basis(system_fill))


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
