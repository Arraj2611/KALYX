"""Fetcher (throttle, retries, refusal stop) and UrllibTransport (against a loopback server only)."""

from __future__ import annotations

import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harness.sensors.nse_fetch import (
    Fetcher,
    FetchResult,
    Outcome,
    RefusedError,
    Response,
    UrllibTransport,
)

URL = "https://nsearchives.nseindia.com/content/example.zip"
BACKOFF = (2.0, 5.0, 15.0)


class FakeTransport:
    """Scripted per-URL replies: each item is a Response or an exception instance to raise."""

    def __init__(self, script: dict[str, list]):
        self.script = {u: list(items) for u, items in script.items()}
        self.calls: list[str] = []

    def get(self, url: str) -> Response:
        self.calls.append(url)
        item = self.script[url].pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClock:
    """Monotonic time that only advances through sleep."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def make_fetcher(transport, clock: FakeClock | None = None, **kwargs):
    clock = clock or FakeClock()
    fetcher = Fetcher(transport, sleep=clock.sleep, monotonic=clock.monotonic, **kwargs)
    return fetcher, clock


def test_200_is_ok_with_body():
    transport = FakeTransport({URL: [Response(200, b"zipbytes")]})
    fetcher, clock = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result == FetchResult(Outcome.OK, 200, b"zipbytes")
    assert transport.calls == [URL]
    assert clock.sleeps == []


def test_404_is_not_found_and_not_retried():
    transport = FakeTransport({URL: [Response(404, b"nope")]})
    fetcher, clock = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result.outcome is Outcome.NOT_FOUND
    assert result.status == 404
    assert transport.calls == [URL]
    assert clock.sleeps == []


def test_5xx_and_timeouts_are_retried_then_transient():
    transport = FakeTransport({URL: [Response(503, b""), TimeoutError("slow"), OSError("reset")]})
    fetcher, clock = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result.outcome is Outcome.TRANSIENT
    assert result.status is None  # last attempt raised, so there was no status
    assert "reset" in result.detail
    assert len(transport.calls) == 3
    assert clock.sleeps == [BACKOFF[0], BACKOFF[1]]


def test_a_5xx_followed_by_200_succeeds():
    transport = FakeTransport({URL: [Response(500, b""), Response(200, b"ok")]})
    fetcher, clock = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result == FetchResult(Outcome.OK, 200, b"ok")
    assert clock.sleeps == [BACKOFF[0]]


def test_403_after_all_attempts_raises_refused_error_naming_the_url():
    transport = FakeTransport({URL: [Response(403, b"")] * 3})
    fetcher, clock = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert URL in str(err.value)
    assert "403" in str(err.value)
    assert len(transport.calls) == 3
    assert clock.sleeps == [BACKOFF[0], BACKOFF[1]]


def test_a_403_that_clears_on_retry_is_not_a_refusal():
    transport = FakeTransport({URL: [Response(403, b""), Response(200, b"ok")]})
    fetcher, _ = make_fetcher(transport)
    assert fetcher.fetch(URL).outcome is Outcome.OK


def test_429_raises_refused_error():
    transport = FakeTransport({URL: [Response(429, b"")] * 3})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert "429" in str(err.value)
    assert URL in str(err.value)


def test_consecutive_requests_are_spaced_by_at_least_min_gap():
    other = URL + "2"
    transport = FakeTransport({URL: [Response(200, b"a")], other: [Response(200, b"b")]})
    fetcher, clock = make_fetcher(transport, min_gap_s=1.0, jitter_s=0.3, rng=random.Random(7))
    fetcher.fetch(URL)
    assert clock.sleeps == []  # nothing to wait for before the very first request
    fetcher.fetch(other)
    waited = sum(clock.sleeps)
    assert 1.0 <= waited <= 1.3


def test_time_already_spent_counts_toward_the_gap():
    other = URL + "2"
    transport = FakeTransport({URL: [Response(200, b"a")], other: [Response(200, b"b")]})
    fetcher, clock = make_fetcher(transport, min_gap_s=1.0, jitter_s=0.0)
    fetcher.fetch(URL)
    clock.now += 0.6  # the caller spent 0.6s elsewhere
    fetcher.fetch(other)
    assert clock.sleeps == [pytest.approx(0.4)]


def test_jitter_is_deterministic_with_a_seeded_rng():
    def waits(seed: int) -> list[float]:
        urls = [URL + str(i) for i in range(4)]
        transport = FakeTransport({u: [Response(200, b"")] for u in urls})
        fetcher, clock = make_fetcher(transport, rng=random.Random(seed))
        for u in urls:
            fetcher.fetch(u)
        return clock.sleeps

    first = waits(42)
    assert first == waits(42)
    assert len(first) == 3 and all(1.0 <= w <= 1.3 for w in first)
    assert first != waits(43)


# ---- UrllibTransport against a loopback server (never the real NSE) ----


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _reply(self, status: int, body: bytes = b"", cookie: str | None = None) -> None:
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        server = self.server
        server.hits.append(self.path)
        server.seen_headers.append(dict(self.headers))
        has_cookie = "sess=abc" in (self.headers.get("Cookie") or "")
        if self.path == "/warm":
            self._reply(200, b"warm", cookie="sess=abc; Path=/")
        elif self.path == "/echo-cookie":
            self._reply(200, (self.headers.get("Cookie") or "").encode())
        elif self.path == "/guarded":
            if has_cookie:
                self._reply(200, b"secret")
            else:
                self._reply(403, b"denied")
        elif self.path == "/always403":
            self._reply(403, b"denied")
        elif self.path == "/missing":
            self._reply(404, b"nothing here")
        else:
            self._reply(200, b"plain")


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.hits = []
    httpd.seen_headers = []
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield httpd, base
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_urllib_transport_constructs_without_touching_the_network():
    transport = UrllibTransport()
    assert transport is not None


def test_warm_up_cookie_is_sent_on_the_next_get(server):
    httpd, base = server
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    transport.warm_up()
    response = transport.get(base + "/echo-cookie")
    assert response.status == 200
    assert b"sess=abc" in response.body


def test_403_triggers_one_warm_up_and_one_retry_which_succeeds(server):
    httpd, base = server
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    response = transport.get(base + "/guarded")
    assert response == Response(200, b"secret")
    assert httpd.hits == ["/guarded", "/warm", "/guarded"]


def test_a_second_403_after_the_re_warm_is_returned_not_raised(server):
    httpd, base = server
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    response = transport.get(base + "/always403")
    assert response.status == 403
    assert response.body == b"denied"
    assert httpd.hits == ["/always403", "/warm", "/always403"]


def test_get_returns_status_and_body_for_404_and_200(server):
    httpd, base = server
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    assert transport.get(base + "/missing") == Response(404, b"nothing here")
    assert transport.get(base + "/ok") == Response(200, b"plain")
    assert "/warm" not in httpd.hits  # neither 404 nor 200 re-warms


def test_referer_and_user_agent_are_sent(server):
    httpd, base = server
    transport = UrllibTransport(user_agent="TestAgent/1.0", timeout_s=5.0, warm_url=base + "/warm")
    transport.get(base + "/ok")
    headers = httpd.seen_headers[-1]
    assert headers["Referer"] == "https://www.nseindia.com/"
    assert headers["User-Agent"] == "TestAgent/1.0"
