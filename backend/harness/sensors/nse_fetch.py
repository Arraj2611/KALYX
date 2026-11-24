"""Polite NSE archive fetching: one request per second with jitter, bounded retries, stop on refusal.

The Fetcher owns the politeness rules and is tested with a scripted transport. UrllibTransport is the
real stdlib HTTP client (cookie jar, browser-like headers); it is only ever exercised against a loopback
server in tests.
"""

from __future__ import annotations

import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from http.cookiejar import CookieJar
from typing import Callable, Protocol

NSE_HOME = "https://www.nseindia.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_REFUSAL_STATUSES = (403, 429)


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes


class Transport(Protocol):
    def get(self, url: str) -> Response:
        """Return the response for any HTTP status; may raise OSError or TimeoutError."""
        ...


class Outcome(str, Enum):
    OK = "ok"
    NOT_FOUND = "not_found"
    TRANSIENT = "transient"


@dataclass(frozen=True)
class FetchResult:
    outcome: Outcome
    status: int | None
    body: bytes = b""
    detail: str = ""


class RefusedError(RuntimeError):
    """The server keeps answering 403 or 429 after the backoff attempts: stop the whole run."""


class Fetcher:
    def __init__(
        self,
        transport: Transport,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        min_gap_s: float = 1.0,
        jitter_s: float = 0.3,
        max_attempts: int = 3,
        backoff_s: tuple[float, ...] = (2.0, 5.0, 15.0),
        rng: random.Random | None = None,
    ) -> None:
        self._transport = transport
        self._sleep = sleep
        self._monotonic = monotonic
        self._min_gap_s = min_gap_s
        self._jitter_s = jitter_s
        self._max_attempts = max_attempts
        self._backoff_s = backoff_s
        self._rng = rng or random.Random()
        self._last_request_at: float | None = None

    def fetch(self, url: str) -> FetchResult:
        status: int | None = None
        detail = ""
        for attempt in range(self._max_attempts):
            if attempt > 0:
                self._sleep(self._backoff_s[min(attempt - 1, len(self._backoff_s) - 1)])
            self._throttle()
            try:
                response = self._transport.get(url)
            except (OSError, TimeoutError) as exc:
                self._last_request_at = self._monotonic()
                status, detail = None, f"{type(exc).__name__}: {exc}"
                continue
            self._last_request_at = self._monotonic()
            status = response.status
            if status == 200:
                return FetchResult(Outcome.OK, status, response.body)
            if status == 404:
                return FetchResult(Outcome.NOT_FOUND, status)
            detail = f"HTTP {status}"
            if status in _REFUSAL_STATUSES or status >= 500:
                continue
            return FetchResult(Outcome.TRANSIENT, status, detail=detail)  # unexpected status: do not hammer
        if status in _REFUSAL_STATUSES:
            raise RefusedError(f"{url} refused with HTTP {status} after {self._max_attempts} attempts")
        return FetchResult(Outcome.TRANSIENT, status, detail=detail)

    def _throttle(self) -> None:
        if self._last_request_at is None:
            return
        gap = self._min_gap_s + self._rng.uniform(0.0, self._jitter_s)
        remaining = gap - (self._monotonic() - self._last_request_at)
        if remaining > 0:
            self._sleep(remaining)


class UrllibTransport:
    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_s: float = 40.0,
        warm_url: str = NSE_HOME,
    ) -> None:
        self._user_agent = user_agent
        self._timeout_s = timeout_s
        self._warm_url = warm_url
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def warm_up(self) -> None:
        """Visit the home page so the cookie jar holds the session cookies the archive expects."""
        self._request(self._warm_url)

    def get(self, url: str) -> Response:
        response = self._request(url)
        if response.status in (401, 403):
            self.warm_up()
            response = self._request(url)
        return response

    def _request(self, url: str) -> Response:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": self._user_agent, "Referer": NSE_HOME, "Accept": "*/*"},
        )
        try:
            with self._opener.open(request, timeout=self._timeout_s) as handle:
                return Response(handle.status, handle.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return Response(exc.code, exc.read())
