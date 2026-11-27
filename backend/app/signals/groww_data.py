"""Read-only NIFTY market data from Groww: it reads, and wraps nothing that trades.

The SDK object, the keys and the access token stay private. Every failure leaves here as a ``DataError`` whose text
has the secrets removed and which does not carry the original exception.
"""

from __future__ import annotations

import csv
import io
import math
import os
import re
import time
from collections import deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from zoneinfo import ZoneInfo

import httpx
import pyotp
from growwapi import GrowwAPI
from growwapi.groww.exceptions import GrowwAPIAuthenticationException, GrowwAPIAuthorisationException
from pydantic import SecretStr

from app.signals.models import Candle, CandleList, Clock, Contract, DataError, Quote
from app.signals.settings import SignalSettings

_IST = ZoneInfo("Asia/Kolkata")
_KEYS_RESET_AT = clock_time(6, 0)  # India time: a login from before the last reset is no longer used

# Ceilings that no setting can raise (Groww documents 10 a second and 300 a minute for live data).
_MAX_PER_SECOND = 8
_MAX_PER_MINUTE = 240

_REQUEST_TIMEOUT_SECONDS = 10  # the SDK waits for ever unless told otherwise
_DOWNLOAD_TIMEOUT_SECONDS = 60
_CHAIN_KEPT_FOR = timedelta(seconds=5)  # so strikes() and greeks() of one cycle cost one request
_REFUSAL_LOGIN_GAP = timedelta(seconds=60)  # calls that stay refused must not log in again each time
_ERROR_TEXT_LIMIT = 300
# After a failed login nothing is sent to log in until this gap has passed; it doubles with each further failure.
_FIRST_LOGIN_GAP = timedelta(seconds=5)
_LONGEST_LOGIN_GAP = timedelta(seconds=60)

_REFUSAL_CODES = {"401", "403", "GA005"}  # GA005: not authorised for this operation
_BEARER = re.compile(r"bearer\s+[^\s'\",}\\]+", re.IGNORECASE)
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]+)*")

_GREEKS = ("delta", "gamma", "theta", "vega", "rho", "iv")
_INSTRUMENT_COLUMNS = frozenset({
    "exchange", "segment", "instrument_type", "underlying_symbol", "trading_symbol", "expiry_date", "strike_price",
    "lot_size", "tick_size",
})


class _QuietGrowwAPI(GrowwAPI):
    """The SDK without the changelog step of its constructor.

    That step sends a request with no timeout, so it can hang for ever, and wraps stdout and stderr once more on
    every construction until printing recurses too deep.
    """

    def _display_changelog(self) -> None:
        pass


class _Throttle:
    """At most so many requests in any second and in any minute, counted over the moments they were sent."""

    def __init__(self, per_second: int, per_minute: int, clock: Clock, sleep: Callable[[float], None]) -> None:
        self._limits = (
            (timedelta(seconds=1), min(per_second, _MAX_PER_SECOND)),
            (timedelta(seconds=60), min(per_minute, _MAX_PER_MINUTE)),
        )
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[datetime] = deque()

    def wait(self) -> None:
        """Return when one more request may be sent, and count it as sent."""
        while True:
            now = self._clock()
            if self._sent and self._sent[-1] > now:  # the clock was moved back
                self._sent = deque(min(moment, now) for moment in self._sent)
            while self._sent and now - self._sent[0] >= self._limits[-1][0]:
                self._sent.popleft()
            delay = timedelta(0)
            for window, limit in self._limits:
                if len(self._sent) >= limit:
                    delay = max(delay, self._sent[-limit] + window - now)
            if delay <= timedelta(0):
                self._sent.append(now)
                return
            self._sleep(delay.total_seconds())


class GrowwData:
    """``MarketData`` from Groww. Logs in when first needed and again after the daily reset.

    Not safe to share between threads.
    """

    def __init__(
        self,
        api_key: SecretStr,
        totp_secret: SecretStr,
        cache_dir: Path,
        clock: Clock,
        settings: SignalSettings,
        sdk: Any = _QuietGrowwAPI,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = api_key
        self._totp_secret = totp_secret
        self._cache_dir = Path(cache_dir)
        self._clock = clock
        self._sdk = sdk
        self._throttle = _Throttle(settings.per_second, settings.per_minute, clock, sleep)
        self._api: Any = None
        self._logged_in_at: Optional[datetime] = None
        self._refusal_login_at: Optional[datetime] = None
        self._failed_login: Optional[tuple[datetime, timedelta, str]] = None  # when, the gap after it, why
        self._issued: list[SecretStr] = []  # every token and one-time code of this run, to remove from error text
        self._instruments: Optional[tuple[date, list[Contract]]] = None
        self._chains: dict[date, tuple[datetime, dict, dict]] = {}

    def __repr__(self) -> str:
        return "GrowwData(read only)"

    # --- what can be read -----------------------------------------------------------------------------------------

    def contracts(self, day: date) -> list[Contract]:
        today = self._now().astimezone(_IST).date()
        if self._instruments is None or self._instruments[0] != today:
            self._instruments = (today, self._load_instruments(today))
        return [contract for contract in self._instruments[1] if contract.expiry >= day]

    def index_price(self) -> float:
        answer = self._call("index price", lambda api: api.get_ltp(
            exchange_trading_symbols="NSE_NIFTY",
            segment=GrowwAPI.SEGMENT_CASH,
            timeout=_REQUEST_TIMEOUT_SECONDS,
        ))
        with self._reading("index price"):
            price = _positive(answer["NSE_NIFTY"])
            if price is None:
                raise ValueError("no positive price")
            return price

    def candles_5m(self, start: datetime, end: datetime) -> list[Candle]:
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("candle times must be timezone-aware")
        answer = self._call("candles", lambda api: api.get_historical_candles(
            exchange="NSE",
            segment=GrowwAPI.SEGMENT_CASH,
            groww_symbol="NSE-NIFTY",
            start_time=_india_text(start),
            end_time=_india_text(end),
            candle_interval=GrowwAPI.CANDLE_INTERVAL_MIN_5,
            timeout=_REQUEST_TIMEOUT_SECONDS,
        ))
        with self._reading("candles"):
            rows = _a(list, answer["candles"])
        good: list[Candle] = []
        problem = ""
        for row in rows:  # one bar that cannot be read is skipped, not the whole answer
            try:
                good.append(_candle(row))
            except Exception as error:
                problem = problem or self._describe("candle", error)
        skipped = len(rows) - len(good)
        if rows and not good:
            raise DataError(f"candles: none of {skipped} could be read; first: {problem}"[:_ERROR_TEXT_LIMIT])
        return CandleList(sorted(good, key=lambda candle: candle.start), skipped, problem)

    def strikes(self, expiry: date) -> dict[float, dict[str, str]]:
        return {strike: dict(symbols) for strike, symbols in self._chain(expiry)[1].items()}

    def greeks(self, expiry: date) -> dict[str, dict]:
        return {symbol: dict(values) for symbol, values in self._chain(expiry)[2].items()}

    def quote(self, symbol: str) -> Quote:
        what = f"quote {symbol}"
        answer = self._call(what, lambda api: api.get_quote(
            trading_symbol=symbol,
            exchange="NSE",
            segment=GrowwAPI.SEGMENT_FNO,
            timeout=_REQUEST_TIMEOUT_SECONDS,
        ))
        received_at = self._now()
        with self._reading(what):
            depth = _a(dict, answer)["depth"]
            bid, bid_qty = _best(depth, "buy")
            ask, ask_qty = _best(depth, "sell")
            return Quote(
                symbol=symbol,
                last_price=_positive(answer["last_price"]),
                bid=bid,
                ask=ask,
                bid_qty=bid_qty,
                ask_qty=ask_qty,
                open_interest=_positive(answer.get("open_interest")),
                volume=_positive(answer.get("volume")),
                last_trade_time=_trade_time(answer.get("last_trade_time")),
                received_at=received_at,
            )

    # --- instrument list ------------------------------------------------------------------------------------------

    def _load_instruments(self, today: date) -> list[Contract]:
        """Today's list: from the cache, or downloaded and kept only if it can be read."""
        path = self._cache_dir / f"instruments-{today.isoformat()}.csv"
        try:
            if path.exists():
                return _parse_instruments(path.read_bytes())
            response = httpx.get(GrowwAPI.INSTRUMENT_CSV_URL, timeout=_DOWNLOAD_TIMEOUT_SECONDS,
                                 follow_redirects=True)
            response.raise_for_status()
            contracts = _parse_instruments(response.content)
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_name(path.name + ".part")
            part.write_bytes(response.content)
            os.replace(part, path)  # a half-written file never counts as today's list
            return contracts
        except Exception as error:
            problem = self._describe("instrument list", error)
        raise DataError(problem)

    # --- option chain ---------------------------------------------------------------------------------------------

    def _chain(self, expiry: date) -> tuple[datetime, dict, dict]:
        """Strikes and Greeks of one expiry. The chain's prices, volume and open interest are zeros: dropped here."""
        kept = self._chains.get(expiry)
        if kept is not None and timedelta(0) <= self._now() - kept[0] < _CHAIN_KEPT_FOR:
            return kept
        answer = self._call("option chain", lambda api: api.get_option_chain(
            exchange="NSE",
            underlying="NIFTY",
            expiry_date=expiry.isoformat(),
            timeout=_REQUEST_TIMEOUT_SECONDS,
        ))
        received_at = self._now()
        strikes: dict[float, dict[str, str]] = {}
        greeks: dict[str, dict] = {}
        with self._reading("option chain"):
            for text, legs in _a(dict, answer["strikes"]).items():
                symbols = strikes[_positive_text(text)] = {}
                for kind in ("CE", "PE"):
                    if kind not in _a(dict, legs):
                        continue
                    leg = _a(dict, legs[kind])
                    symbol = symbols[kind] = _text(leg["trading_symbol"])
                    if leg.get("greeks") is not None:
                        values = _a(dict, leg["greeks"])
                        greeks[symbol] = {name: _number(values.get(name)) for name in _GREEKS}
        self._chains[expiry] = (received_at, strikes, greeks)
        return self._chains[expiry]

    # --- requests -------------------------------------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock().astimezone(timezone.utc)

    def _call(self, what: str, send: Callable[[Any], Any]) -> Any:
        """One API request, with one new login and a second try if it is refused."""
        if self._api is None or self._logged_in_at < _last_reset(self._now()):
            self._login()
        answer, problem, refused = self._attempt(what, send)
        if refused and (self._refusal_login_at is None or self._now() - self._refusal_login_at >= _REFUSAL_LOGIN_GAP):
            self._refusal_login_at = self._now()
            self._login()
            answer, problem, refused = self._attempt(what, send)
        if problem is not None:
            raise DataError(problem)
        return answer

    def _attempt(self, what: str, send: Callable[[Any], Any]) -> tuple[Any, Optional[str], bool]:
        """The answer, or the scrubbed problem and whether it was a refusal."""
        self._throttle.wait()
        try:
            return send(self._api), None, False
        except Exception as error:
            return None, self._describe(what, error), _is_refusal(error)

    def _login(self) -> None:
        """A new session in place of the old one, which stays as it was if this fails.

        Inside the gap after a failure, that failure is raised again and nothing is sent.
        """
        if self._failed_login is not None:
            failed_at, gap, problem = self._failed_login
            if timedelta(0) <= self._now() - failed_at < gap:
                raise DataError(problem)
        try:
            self._throttle.wait()
            started = self._now()
            token = self._sdk.get_access_token(
                api_key=self._api_key.get_secret_value().strip(),
                totp=self._one_time_code(),
            )
            if not isinstance(token, str) or not token.strip():
                raise DataError("no access token in the answer")
            self._issued.append(SecretStr(token))
            api = self._sdk(token)
        except Exception as error:
            problem = self._describe("Groww login", error)
        else:
            self._api, self._logged_in_at, self._failed_login = api, started, None
            return
        gap = _FIRST_LOGIN_GAP
        if self._failed_login is not None:
            gap = min(self._failed_login[1] * 2, _LONGEST_LOGIN_GAP)
        self._failed_login = (self._now(), gap, problem)
        # Raised outside the handler, so the original, which may hold a secret, is not attached to it.
        raise DataError(problem)

    def _one_time_code(self) -> str:
        code = pyotp.TOTP(self._totp_secret.get_secret_value().strip()).now()
        self._issued.append(SecretStr(code))
        return code

    # --- error text -----------------------------------------------------------------------------------------------

    @contextmanager
    def _reading(self, what: str) -> Iterator[None]:
        """Anything that goes wrong while reading an answer means it did not have the expected shape."""
        try:
            yield
        except Exception as error:
            # The text may quote the answer, so it is cleaned like any other.
            raise DataError(self._describe(f"{what}: unexpected answer, reading", error)) from None

    def _describe(self, what: str, error: Exception) -> str:
        """Error text safe to log or store. Secrets are removed before it is cut, so no part of one is left."""
        return self._scrub(f"{what} failed: {type(error).__name__}: {error}")[:_ERROR_TEXT_LIMIT]

    def _scrub(self, text: str) -> str:
        secrets: set[str] = set()
        for held in (self._api_key, self._totp_secret, *self._issued):
            value = held.get_secret_value()
            compact = value.replace(" ", "")
            secrets.update((value, value.strip(), compact.strip(), compact.strip().upper()))
        for secret in sorted((s for s in secrets if s.strip()), key=len, reverse=True):
            text = text.replace(secret, "***")
        return _JWT.sub("***", _BEARER.sub("Bearer ***", text))


def _is_refusal(error: Exception) -> bool:
    if isinstance(error, (GrowwAPIAuthenticationException, GrowwAPIAuthorisationException)):
        return True
    return str(getattr(error, "code", "")) in _REFUSAL_CODES or "access forbidden" in str(error).lower()


def _last_reset(now: datetime) -> datetime:
    local = now.astimezone(_IST)
    reset = datetime.combine(local.date(), _KEYS_RESET_AT, tzinfo=_IST)
    return reset if reset <= local else reset - timedelta(days=1)


def _india_text(moment: datetime) -> str:
    return moment.astimezone(_IST).strftime("%Y-%m-%d %H:%M:%S")


# --- reading answers ----------------------------------------------------------------------------------------------


def _a(kind: type, value: Any) -> Any:
    if not isinstance(value, kind):
        raise TypeError(f"expected a {kind.__name__}, got {type(value).__name__}")
    return value


def _text(value: Any) -> str:
    if not _a(str, value).strip():
        raise ValueError("empty text")
    return value


def _number(value: Any) -> Optional[float]:
    """``None`` when absent or not finite; text and other types are refused."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"expected a number, got {type(value).__name__}")
    number = float(value)
    return number if math.isfinite(number) else None


def _positive(value: Any) -> Optional[float]:
    """A price, quantity, volume or open interest: Groww sends 0 where it has none, so only above 0 counts."""
    number = _number(value)
    return number if number is not None and number > 0 else None


def _best(depth: Any, side: str) -> tuple[Optional[float], Optional[float]]:
    """Price and quantity of the first level of one side. Without a price there is no quantity either."""
    if depth is None:
        return None, None
    levels = _a(dict, depth).get(side)
    if levels is None or not _a(list, levels):
        return None, None
    top = _a(dict, levels[0])
    price = _positive(top.get("price"))
    return (price, _positive(top.get("quantity"))) if price is not None else (None, None)


def _trade_time(value: Any) -> Optional[datetime]:
    """Groww sends epoch seconds although its documents say milliseconds; both are understood."""
    stamp = _positive(value)
    if stamp is None:
        return None
    return datetime.fromtimestamp(stamp / 1000 if stamp > 10**11 else stamp, timezone.utc)


def _candle(row: Any) -> Candle:
    """``[time, open, high, low, close, ...]``, the time being India wall-clock text."""
    text, *values = _a(list, row)[:5]
    start = datetime.fromisoformat(_a(str, text))
    if start.utcoffset() is None:
        start = start.replace(tzinfo=_IST)
    prices = [_positive(value) for value in values]
    if len(prices) != 4 or None in prices:
        raise ValueError(f"candle at {text} lacks a positive open, high, low and close")
    return Candle(start.astimezone(timezone.utc), *prices)


def _positive_text(text: Any) -> float:
    number = float(_a(str, text))
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"expected a number above 0, got {text!r}")
    return number


def _parse_instruments(content: bytes) -> list[Contract]:
    """The NIFTY option contracts in the instrument file. Every value in it is text."""
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    missing = _INSTRUMENT_COLUMNS - set(reader.fieldnames or ())
    if missing:
        raise ValueError(f"columns missing: {', '.join(sorted(missing))}")
    contracts = []
    for row in reader:
        if (row["exchange"], row["segment"], row["underlying_symbol"]) != ("NSE", "FNO", "NIFTY"):
            continue
        if row["instrument_type"] not in ("CE", "PE"):
            continue
        lot_size = int(row["lot_size"])
        if lot_size <= 0:
            raise ValueError("lot size must be above 0")
        contracts.append(Contract(
            symbol=_text(row["trading_symbol"]),
            kind=row["instrument_type"],
            strike=_positive_text(row["strike_price"]),
            expiry=date.fromisoformat(row["expiry_date"]),
            lot_size=lot_size,
            tick=_positive_text(row["tick_size"]),
        ))
    if not contracts:
        raise ValueError("no NIFTY option contracts in it")
    return sorted(contracts, key=lambda c: (c.expiry, c.strike, c.kind))
