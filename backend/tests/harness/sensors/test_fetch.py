"""Fetcher (throttle, retries, refusal stop) and UrllibTransport (against a loopback server only)."""

from __future__ import annotations

import http.client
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


def test_a_persistent_401_is_a_refusal_like_403():
    transport = FakeTransport({URL: [Response(401, b"")] * 3})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert "401" in str(err.value) and URL in str(err.value)
    assert len(transport.calls) == 3


def test_a_401_that_clears_on_retry_is_not_a_refusal():
    transport = FakeTransport({URL: [Response(401, b""), Response(200, b"ok")]})
    fetcher, _ = make_fetcher(transport)
    assert fetcher.fetch(URL).outcome is Outcome.OK


def test_the_refusal_message_says_when_the_warm_up_was_refused_too():
    transport = FakeTransport({URL: [Response(403, b"", warm_up_status=403)] * 3})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert "warm-up" in str(err.value) and "refused" in str(err.value)


def test_the_refusal_message_does_not_blame_a_warm_up_that_worked():
    transport = FakeTransport({URL: [Response(403, b"", warm_up_status=200)] * 3})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert "warm-up" not in str(err.value)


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


@pytest.mark.parametrize(
    "script",
    [
        [Response(403, b""), Response(403, b""), Response(503, b"")],
        [Response(429, b""), Response(429, b""), TimeoutError("slow")],
        [Response(403, b""), Response(403, b""), OSError("reset")],
        [Response(403, b""), Response(403, b""), Response(401, b"")],
        [Response(403, b""), Response(503, b""), Response(403, b"")],
    ],
)
def test_a_refusal_seen_in_any_attempt_is_not_forgotten(script):
    transport = FakeTransport({URL: script})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert URL in str(err.value)


def test_refusal_message_names_the_refusal_status_not_the_last_status():
    transport = FakeTransport({URL: [Response(429, b""), Response(429, b""), Response(503, b"")]})
    fetcher, _ = make_fetcher(transport)
    with pytest.raises(RefusedError) as err:
        fetcher.fetch(URL)
    assert "429" in str(err.value)


def test_pure_5xx_run_stays_transient():
    transport = FakeTransport({URL: [Response(503, b"")] * 3})
    fetcher, _ = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result.outcome is Outcome.TRANSIENT
    assert result.status == 503


def test_403_then_404_is_not_a_refusal():
    transport = FakeTransport({URL: [Response(403, b""), Response(404, b"")]})
    fetcher, _ = make_fetcher(transport)
    assert fetcher.fetch(URL).outcome is Outcome.NOT_FOUND


def test_http_client_errors_are_retried_like_timeouts():
    transport = FakeTransport({URL: [http.client.IncompleteRead(b"x"), Response(200, b"ok")]})
    fetcher, clock = make_fetcher(transport)
    assert fetcher.fetch(URL) == FetchResult(Outcome.OK, 200, b"ok")
    assert clock.sleeps == [BACKOFF[0]]


@pytest.mark.parametrize(
    "error",
    [http.client.IncompleteRead(b"x"), http.client.BadStatusLine("junk"), http.client.LineTooLong("line")],
)
def test_http_client_errors_on_every_attempt_are_transient(error):
    transport = FakeTransport({URL: [error, error, error]})
    fetcher, clock = make_fetcher(transport)
    result = fetcher.fetch(URL)
    assert result.outcome is Outcome.TRANSIENT
    assert result.status is None
    assert len(transport.calls) == 3
    assert clock.sleeps == [BACKOFF[0], BACKOFF[1]]


def test_a_failed_request_still_counts_toward_the_gap():
    other = URL + "2"
    transport = FakeTransport(
        {URL: [http.client.IncompleteRead(b"x")] * 3, other: [Response(200, b"")]}
    )
    fetcher, clock = make_fetcher(transport, min_gap_s=1.0, jitter_s=0.0, max_attempts=1)
    fetcher.fetch(URL)
    fetcher.fetch(other)
    assert clock.sleeps == [pytest.approx(1.0)]


class HookedTransport:
    """A transport with the before_request hook, making several 'real' requests per get()."""

    def __init__(self, requests_per_get: int):
        self.before_request = None
        self.requests_per_get = requests_per_get
        self.real_requests = 0

    def get(self, url: str) -> Response:
        for _ in range(self.requests_per_get):
            if self.before_request is not None:
                self.before_request()
            self.real_requests += 1
        return Response(200, b"")


def test_fetcher_installs_its_throttle_as_the_transport_hook_and_does_not_double_throttle():
    transport = HookedTransport(requests_per_get=3)
    fetcher, clock = make_fetcher(transport, min_gap_s=1.0, jitter_s=0.0)
    assert transport.before_request is not None
    fetcher.fetch(URL)
    # 3 real requests inside one get(): 2 gaps of exactly 1.0, nothing extra before the first request
    assert clock.sleeps == [pytest.approx(1.0), pytest.approx(1.0)]
    fetcher.fetch(URL)
    # the next fetch's first request is also gapped from the previous fetch's last request
    assert clock.sleeps[2:] == [pytest.approx(1.0)] * 3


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
        clock = getattr(server, "clock", None)
        server.hit_times.append(clock.now if clock else None)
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
        elif self.path == "/warm403":
            self._reply(403, b"denied")
        elif self.path == "/always403":
            self._reply(403, b"denied")
        elif self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "/landed")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/missing":
            self._reply(404, b"nothing here")
        else:
            self._reply(200, b"plain")


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.hits = []
    httpd.hit_times = []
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


def test_redirects_are_not_followed(server):
    httpd, base = server
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    response = transport.get(base + "/redir")
    assert response.status == 302
    assert httpd.hits == ["/redir"]
    assert "/landed" not in httpd.hits


def test_before_request_runs_before_each_real_request_of_a_403_flow(server):
    httpd, base = server
    seen_at: list[int] = []
    transport = UrllibTransport(
        timeout_s=5.0, warm_url=base + "/warm", before_request=lambda: seen_at.append(len(httpd.hits))
    )
    assert transport.get(base + "/always403").status == 403
    assert seen_at == [0, 1, 2]  # called before get, warm-up and retry, each time ahead of the server hit
    assert httpd.hits == ["/always403", "/warm", "/always403"]


def test_a_refused_url_keeps_one_gap_between_every_real_request(server):
    httpd, base = server
    clock = FakeClock()
    httpd.clock = clock
    transport = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    fetcher = Fetcher(transport, sleep=clock.sleep, monotonic=clock.monotonic, min_gap_s=1.0, jitter_s=0.3)
    with pytest.raises(RefusedError):
        fetcher.fetch(base + "/always403")
    assert len(httpd.hits) == 9  # 3 attempts x (get, warm-up, retry)
    gaps = [b - a for a, b in zip(httpd.hit_times, httpd.hit_times[1:])]
    assert len(gaps) == 8
    assert all(g >= 1.0 - 1e-9 for g in gaps), gaps


def test_the_transport_reports_the_warm_up_status_on_a_refused_get(server):
    httpd, base = server
    denied = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm403")
    assert denied.get(base + "/always403").warm_up_status == 403
    fine = UrllibTransport(timeout_s=5.0, warm_url=base + "/warm")
    assert fine.get(base + "/always403").warm_up_status == 200
    assert fine.get(base + "/ok").warm_up_status is None  # no warm-up was needed
