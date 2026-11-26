"""Polite NSE archive fetching: one request per second with jitter, bounded retries, stop on refusal.

The Fetcher owns the politeness rules and is tested with a scripted transport. UrllibTransport is the
real stdlib HTTP client (cookie jar, browser-like headers); it is only ever exercised against a loopback
server in tests.
"""

from __future__ import annotations

import http.client
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from http.cookiejar import CookieJar
from typing import Callable, Protocol

NSE_HOME = "https://www.nseindia.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 401 arrives here only after the transport's own re-warm and retry, so a persistent one is a refusal too.
_REFUSAL_STATUSES = (401, 403, 429)


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    # The status of the cookie warm-up the transport made inside this get() (None when it made none). Diagnostic
    # only: it lets a refusal message say that the warm-up itself was refused.
    warm_up_status: int | None = field(default=None, compare=False)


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
    """The server keeps answering 401, 403 or 429 after the backoff attempts: stop the whole run."""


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
        # A transport that makes several real requests per get() (warm-up, retry) throttles each of them
        # through this hook, so the one-request-per-second rule holds for every real request.
        self._hooked = hasattr(transport, "before_request")
        if self._hooked:
            transport.before_request = self._throttle_and_stamp  # type: ignore[attr-defined]

    def fetch(self, url: str) -> FetchResult:
        status: int | None = None
        detail = ""
        refused_status: int | None = None  # a refusal seen in any attempt is never forgotten
        warm_up_refused: int | None = None  # a refused cookie warm-up seen in any attempt
        for attempt in range(self._max_attempts):
            if attempt > 0:
                self._sleep(self._backoff_s[min(attempt - 1, len(self._backoff_s) - 1)])
            if not self._hooked:
                self._throttle_and_stamp()
            try:
                response = self._transport.get(url)
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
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
            if response.warm_up_status in _REFUSAL_STATUSES:
                warm_up_refused = response.warm_up_status
            if status in _REFUSAL_STATUSES:
                refused_status = status
                continue
            if status >= 500:
                continue
            break  # unexpected status: do not hammer
        if refused_status is not None:
            message = f"{url} refused with HTTP {refused_status} after {self._max_attempts} attempts"
            if warm_up_refused is not None:
                message += f"; the cookie warm-up request was itself refused with HTTP {warm_up_refused}"
            raise RefusedError(message)
        return FetchResult(Outcome.TRANSIENT, status, detail=detail)

    def _throttle_and_stamp(self) -> None:
        """Wait out the gap since the previous real request, then mark this request's start."""
        if self._last_request_at is not None:
            gap = self._min_gap_s + self._rng.uniform(0.0, self._jitter_s)
            remaining = gap - (self._monotonic() - self._last_request_at)
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at = self._monotonic()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib then raises HTTPError(3xx), which becomes a plain Response."""

    def redirect_request(self, *args, **kwargs):
        return None


class UrllibTransport:
    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_s: float = 40.0,
        warm_url: str = NSE_HOME,
        before_request: Callable[[], None] | None = None,
    ) -> None:
        self._user_agent = user_agent
        self._timeout_s = timeout_s
        self._warm_url = warm_url
        # Called immediately before every real HTTP request this transport makes (get, warm-up, retry).
        self.before_request = before_request
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar()), _NoRedirect()
        )

    def warm_up(self) -> int:
        """Visit the home page so the cookie jar holds the session cookies the archive expects; return its status."""
        return self._request(self._warm_url).status

    def get(self, url: str) -> Response:
        response = self._request(url)
        if response.status in (401, 403):
            warm_status = self.warm_up()
            retried = self._request(url)
            response = Response(retried.status, retried.body, warm_up_status=warm_status)
        return response

    def _request(self, url: str) -> Response:
        if self.before_request is not None:
            self.before_request()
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
