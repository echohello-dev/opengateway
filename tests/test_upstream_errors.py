"""Upstream failures look the same from the FastAPI and Mojo bridge paths (#127).

The upstream is offline: a transport patched into ``httpx.AsyncClient``.
"""

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway import main
from opengateway.config import get_settings
from opengateway.mojo_bridge import handle_chat, handle_chat_stream, routing

PRIMARY_HOST = "api.openai.com"
FALLBACK_HOST = "api.groq.com"
CHUNK = '{"choices":[{"delta":{"content":"ok"}}]}'
AUTH = "Bearer test-root"


class _Broken(httpx.AsyncByteStream):
    """One good frame, then the connection drops."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield f"data: {CHUNK}\n\n".encode()
        raise httpx.ReadError("connection reset")


class _Heartbeats(httpx.AsyncByteStream):
    """SSE comments and no data. Ends with an empty EOF only if nobody gives up."""

    def __init__(self) -> None:
        self.closed = threading.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(200):
            yield b": ping\n\n"
            await asyncio.sleep(0.01)

    async def aclose(self) -> None:
        self.closed.set()


class Upstream:
    """``modes`` maps a host to a status code or a failure name; default is success."""

    def __init__(self) -> None:
        self.modes: dict[str, int | str] = {}
        self.hosts: list[str] = []
        self.heartbeats = _Heartbeats()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        mode = self.modes.get(request.url.host)
        streaming = json.loads(request.content)["stream"]
        if isinstance(mode, int):
            return httpx.Response(mode, json={"error": {"message": "secret upstream detail"}})
        if mode == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if mode == "refused":
            raise httpx.ConnectError("refused", request=request)
        if mode == "garbage":
            return httpx.Response(200, text="<html>not json</html>")
        if mode == "unreadable":
            return httpx.Response(200, text="data: <html>\n\n")
        if mode in ("empty", "done-only"):
            return httpx.Response(200, text="" if mode == "empty" else "data: [DONE]\n\n")
        if mode == "heartbeats":
            return httpx.Response(200, stream=self.heartbeats)
        if mode == "midstream":
            return httpx.Response(200, stream=_Broken())
        if streaming:
            return httpx.Response(200, text=f"data: {CHUNK}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    fake = Upstream()
    original = httpx.AsyncClient.__init__

    def init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(fake)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setenv("ROOT_KEY", "test-root")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-primary")
    monkeypatch.setenv("HOSTED_PROVIDERS", json.dumps({"groq": {"api_key": "sk-fallback"}}))
    yield fake


def _route(monkeypatch: pytest.MonkeyPatch, fallback: str | None = None) -> None:
    rule = {"model": "m", "primary": "openai", "fallback": fallback}
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()


def _body(stream: bool) -> dict[str, Any]:
    return {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": stream}


def _fastapi(stream: bool) -> tuple[int, str]:
    response = TestClient(main.app).post(
        "/v1/chat/completions", json=_body(stream), headers={"Authorization": AUTH}
    )
    return response.status_code, response.text


def _bridge(stream: bool) -> tuple[int, str]:
    if not stream:
        result = handle_chat(_body(False), AUTH, "")
        return result["status"], result["body"]
    result = handle_chat_stream(_body(True), AUTH, "")
    if result["status"] != 200:
        return result["status"], result["body"]
    frames = []
    while (item := result["handle"].next_chunk(5.0))[0] == 0:
        frames.append(item[1])
    return 200, "".join(frames)


PATHS = pytest.mark.parametrize("send", [_fastapi, _bridge], ids=["fastapi", "bridge"])
STREAMING = pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])


@PATHS
@STREAMING
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        (401, "upstream_auth_failed"),
        (403, "upstream_auth_failed"),
        (400, "upstream_rejected"),
        (429, "upstream_rate_limited"),
        (500, "upstream_unavailable"),
        ("refused", "upstream_unavailable"),
        ("timeout", "upstream_timeout"),
    ],
)
def test_failure_before_first_token_is_a_coded_502(
    mode: int | str,
    code: str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _route(monkeypatch)
    upstream.modes = {PRIMARY_HOST: mode}
    status, text = send(stream)
    assert status == 502, text
    assert json.loads(text)["error"] == {
        "message": "upstream provider error",
        "type": "upstream_error",
        "code": code,
    }
    # Non-retryable failures hit the primary once; retryable ones may use the
    # bounded same-target retry policy (local feature) but never fall back.
    if code in {"upstream_auth_failed", "upstream_rejected"}:
        assert upstream.hosts == [PRIMARY_HOST]
    else:
        assert upstream.hosts
        assert set(upstream.hosts) == {PRIMARY_HOST}


@PATHS
def test_unparseable_unary_reply_is_an_upstream_error(
    send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch)
    upstream.modes = {PRIMARY_HOST: "garbage"}
    status, text = send(False)
    assert status == 502, text
    assert json.loads(text)["error"]["code"] == "upstream_invalid_response"


@PATHS
@STREAMING
@pytest.mark.parametrize("mode", [500, 429, "timeout", "refused"])
def test_retryable_failure_before_first_token_uses_the_fallback(
    mode: int | str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _route(monkeypatch, "groq")
    upstream.modes = {PRIMARY_HOST: mode}
    status, text = send(stream)
    assert status == 200, text
    assert "ok" in text and "error" not in text
    assert upstream.hosts == [PRIMARY_HOST, FALLBACK_HOST]


@PATHS
@STREAMING
def test_exhausted_fallback_reports_the_fallback_failure(
    stream: bool, send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq")
    upstream.modes = {PRIMARY_HOST: 500, FALLBACK_HOST: "timeout"}
    status, text = send(stream)
    assert status == 502, text
    assert json.loads(text)["error"]["code"] == "upstream_timeout"
    assert upstream.hosts[:2] == [PRIMARY_HOST, FALLBACK_HOST]
    assert set(upstream.hosts) == {PRIMARY_HOST, FALLBACK_HOST}


@PATHS
def test_midstream_failure_sends_an_error_event_and_does_not_retry(
    send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq")
    upstream.modes = {PRIMARY_HOST: "midstream"}
    status, text = send(True)
    assert status == 200
    first, error, done, tail = text.split("\n\n")
    assert first == f"data: {CHUNK}"
    assert json.loads(error.removeprefix("data: "))["error"] == {
        "message": "upstream provider error",
        "type": "upstream_error",
        "code": "upstream_unavailable",
    }
    assert (done, tail) == ("data: [DONE]", "")
    assert upstream.hosts == [PRIMARY_HOST]


@PATHS
@STREAMING
def test_success_is_unchanged(
    stream: bool, send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq")
    status, text = send(stream)
    assert status == 200, text
    assert "ok" in text and "error" not in text
    assert upstream.hosts == [PRIMARY_HOST]


@PATHS
@STREAMING
def test_unreadable_anthropic_reply_is_an_invalid_response(
    stream: bool, send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    monkeypatch.setenv("ROUTES_JSON", json.dumps([{"model": "m", "primary": "anthropic"}]))
    get_settings.cache_clear()
    upstream.modes = {"api.anthropic.com": "unreadable"}
    status, text = send(stream)
    assert status == 502, text
    assert json.loads(text)["error"]["code"] == "upstream_invalid_response"


@PATHS
@pytest.mark.parametrize("mode", ["empty", "done-only"])
@pytest.mark.parametrize("on", ["primary", "fallback"])
def test_stream_with_no_data_is_an_invalid_response(
    on: str, mode: str, send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq" if on == "fallback" else None)
    upstream.modes = (
        {PRIMARY_HOST: mode} if on == "primary" else {PRIMARY_HOST: 500, FALLBACK_HOST: mode}
    )
    status, text = send(True)
    assert status == 502, text
    assert json.loads(text)["error"]["code"] == "upstream_invalid_response"


@PATHS
@pytest.mark.parametrize("mode", ["empty", "done-only"])
def test_stream_with_no_data_from_the_primary_uses_the_fallback(
    mode: str, send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq")
    upstream.modes = {PRIMARY_HOST: mode}
    status, text = send(True)
    assert status == 200, text
    assert "ok" in text and "error" not in text
    assert upstream.hosts == [PRIMARY_HOST, FALLBACK_HOST]


@PATHS
def test_heartbeats_without_data_are_cancelled_at_the_deadline(
    send: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _route(monkeypatch, "groq")
    upstream.modes = {PRIMARY_HOST: "heartbeats"}
    monkeypatch.setattr(routing, "first_frame_deadline_s", lambda: 0.2)

    status, text = send(True)

    assert status == 502, text
    assert json.loads(text)["error"]["code"] == "upstream_timeout"
    # The pending read is cancelled, so the socket closes and nothing is retried.
    assert upstream.heartbeats.closed.wait(0.5)
    for thread in threading.enumerate():
        if thread.name == "opengateway-sse-pump":
            thread.join(0.5)
            assert not thread.is_alive()
    assert upstream.hosts == [PRIMARY_HOST]
