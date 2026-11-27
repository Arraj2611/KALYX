"""The bot token is part of Telegram's URL, so it must not get into a log record or an escaping exception, and
text sent in HTML mode must be escaped. Every request here goes to a mock; nothing uses the network."""

import json
import logging
import traceback
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from app.alerts import telegram
from app.alerts.telegram import TelegramAlertService

TOKEN = "123456789:AAH-made_up-token-for-tests"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
HTTP_LOGGERS = (
    "httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
    "httpcore.socks",
)
_REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(telegram.asyncio, "sleep", sleep)
    return sleep


@pytest.fixture
def all_logs(caplog):
    """Every logger at DEBUG, the HTTP ones set explicitly so that no level of theirs hides a record."""
    for name in HTTP_LOGGERS:
        caplog.set_level(logging.DEBUG, logger=name)
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture
def service():
    return TelegramAlertService(bot_token=TOKEN, chat_id="42")


def use_transport(monkeypatch, transport) -> None:
    """The service's real httpx client, answering from ``transport``."""
    monkeypatch.setattr(telegram.httpx, "AsyncClient", lambda **kw: _REAL_CLIENT(transport=transport, **kw))


def answering(monkeypatch, status: int = 200) -> list[httpx.Request]:
    posted: list[httpx.Request] = []

    def handler(request):
        posted.append(request)
        return httpx.Response(status, json={"ok": status == 200})

    use_transport(monkeypatch, httpx.MockTransport(handler))
    return posted


def unreachable(monkeypatch) -> None:
    """Fails the way httpx does, with the URL (and so the token) in the exception's own text."""

    def handler(request):
        raise httpx.ConnectError(f"could not connect to {request.url}", request=request)

    use_transport(monkeypatch, httpx.MockTransport(handler))


def assert_token_in_no_record(caplog) -> None:
    assert caplog.records
    for record in caplog.records:
        everything = logging.Formatter().format(record) + repr(record.__dict__)
        assert TOKEN not in everything, f"{record.name}: token in a record"


def messages_of(caplog, name: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == name]


# --- the token in logs --------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status, described", [(401, "HTTPStatusError (status 401)"),
                                               (500, "HTTPStatusError (status 500)"),
                                               (302, "HTTPStatusError (status 302)")])
async def test_a_failed_send_never_logs_the_bot_token(monkeypatch, all_logs, service, status, described):
    answering(monkeypatch, status)

    await service.send_warning("ACC", "margin")
    assert await service.deliver("again") is False

    assert_token_in_no_record(all_logs)
    own = messages_of(all_logs, "app.alerts.telegram")
    assert any(described in line for line in own)
    assert not any("api.telegram.org" in line for line in own)


@pytest.mark.asyncio
async def test_a_connection_error_is_logged_by_its_class_only(monkeypatch, all_logs, service):
    unreachable(monkeypatch)

    assert await service.deliver("hello") is False

    assert_token_in_no_record(all_logs)
    own = messages_of(all_logs, "app.alerts.telegram")
    assert any(line.endswith("ConnectError") for line in own)
    assert not any("could not connect" in line for line in own)


@pytest.mark.asyncio
async def test_the_request_line_httpx_logs_has_the_token_removed(monkeypatch, all_logs, service):
    answering(monkeypatch)

    assert await service.deliver("hello") is True

    assert_token_in_no_record(all_logs)
    [line] = messages_of(all_logs, "httpx")  # httpx did log the request: the test is looking at the right thing
    assert "https://api.telegram.org/bot<token>/sendMessage" in line and "200" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("status_line", [b"HTTP/1.1 200 OK\r\n", b"HTTP/1.1 401 Unauthorized\r\n"])
async def test_the_debug_records_of_a_real_connection_pool_have_no_token(monkeypatch, all_logs, service,
                                                                        status_line):
    transport = httpx.AsyncHTTPTransport()
    reply = [status_line, b"Content-Length: 0\r\n", b"\r\n"]
    transport._pool = httpcore.AsyncConnectionPool(network_backend=httpcore.AsyncMockBackend(reply))
    use_transport(monkeypatch, transport)

    await service.deliver("hello")

    assert messages_of(all_logs, "httpcore.http11") and messages_of(all_logs, "httpx")
    assert_token_in_no_record(all_logs)


@pytest.mark.parametrize("name", HTTP_LOGGERS)
def test_a_url_logged_by_any_http_logger_is_redacted(all_logs, service, name):
    logging.getLogger(name).debug("request to %s", httpx.URL(URL))

    assert messages_of(all_logs, name) == ["request to https://api.telegram.org/bot<token>/sendMessage"]
    assert_token_in_no_record(all_logs)


def test_the_token_is_redacted_outside_a_url_too(all_logs, service):
    logging.getLogger("httpcore.http11").debug(f"headers token={TOKEN}")

    assert_token_in_no_record(all_logs)


def test_other_lines_of_the_http_loggers_are_left_alone(all_logs, service):
    logging.getLogger("httpx").info("HTTP Request: %s %d", "GET https://example.test/bot/1", 200)

    [record] = [r for r in all_logs.records if r.name == "httpx"]
    assert record.getMessage() == "HTTP Request: GET https://example.test/bot/1 200"
    assert record.args == ("GET https://example.test/bot/1", 200)


def test_many_services_install_one_filter_and_all_their_tokens_are_redacted(all_logs):
    TelegramAlertService("111:first-made-up", "1")
    TelegramAlertService("222:second-made-up", "1")

    logging.getLogger("httpx").info("111:first-made-up 222:second-made-up")

    assert messages_of(all_logs, "httpx") == ["<token> <token>"]
    for name in HTTP_LOGGERS:
        installed = [f for f in logging.getLogger(name).filters if type(f).__module__ == telegram.__name__]
        assert len(installed) == 1


# --- the token in exceptions --------------------------------------------------------------------------------------


def everything_about(error: BaseException) -> str:
    seen, waiting, text = set(), [error], "".join(traceback.format_exception(error))
    while waiting:
        one = waiting.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        text += f"{one!r} {one} {one.args!r} {one.__dict__!r}"
        waiting += [one.__cause__, one.__context__]
    return text


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [lambda mp: answering(mp, 401), unreachable])
@pytest.mark.parametrize("send", ["_send_message", "_send_with_retry"])
async def test_no_escaping_exception_carries_the_token(monkeypatch, service, fail, send):
    fail(monkeypatch)

    with pytest.raises(Exception) as caught:
        await getattr(service, send)("hello")

    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert TOKEN not in everything_about(caught.value)


@pytest.mark.asyncio
async def test_a_token_that_makes_no_url_still_does_not_get_out(monkeypatch, all_logs):
    answering(monkeypatch)
    broken = TelegramAlertService(f"{TOKEN}\n", "42")

    with pytest.raises(Exception) as caught:
        await broken._send_message("hello")
    assert await broken.deliver("hello") is False

    assert TOKEN not in everything_about(caught.value)
    assert_token_in_no_record(all_logs)


# --- deliver ------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deliver_returns_false_on_failure_true_on_success(monkeypatch, service, no_waiting):
    posted = answering(monkeypatch, 400)
    assert await service.deliver("hello") is False
    assert len(posted) == 3 and [c.args[0] for c in no_waiting.await_args_list] == [2, 4]

    posted = answering(monkeypatch)
    assert await service.deliver("hello") is True
    assert len(posted) == 1 and str(posted[0].url) == URL


@pytest.mark.asyncio
async def test_deliver_succeeds_when_a_retry_does(monkeypatch, service):
    statuses = iter([502, 502, 200])
    use_transport(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(next(statuses))))

    assert await service.deliver("hello") is True


@pytest.mark.asyncio
async def test_deliver_does_not_raise_whatever_goes_wrong(monkeypatch, service, all_logs):
    monkeypatch.setattr(service, "_send_message", AsyncMock(side_effect=RuntimeError(f"boom {TOKEN}")))

    assert await service.deliver("hello") is False

    assert_token_in_no_record(all_logs)


@pytest.mark.asyncio
async def test_deliver_of_an_unconfigured_service_is_false_and_sends_nothing(monkeypatch):
    posted = answering(monkeypatch)

    assert await TelegramAlertService("", "").deliver("hello") is False
    assert posted == []


# --- HTML mode ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_angle_brackets_are_escaped(monkeypatch, service):
    posted = answering(monkeypatch)

    assert await service.deliver('Wrong if NIFTY < 25610 & "never" > 1') is True

    body = json.loads(posted[0].content)
    assert body["text"] == 'Wrong if NIFTY &lt; 25610 &amp; "never" &gt; 1'
    assert body["parse_mode"] == "HTML" and body["chat_id"] == "42"


@pytest.mark.asyncio
async def test_the_older_alert_methods_are_escaped_too(monkeypatch, service):
    posted = answering(monkeypatch)

    await service.send_critical("ACC", "loss > limit")

    assert "loss &gt; limit" in json.loads(posted[0].content)["text"]
