from codecs import BOM_UTF8

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.main import app
from opengateway.mojo_bridge import handle_chat_stream
from opengateway.providers.base import ChatRequest
from opengateway.providers.openai import OpenAIProvider


@pytest.mark.parametrize("space", [" ", ""], ids=["with-space", "without-space"])
async def test_chat_stream_accepts_optional_data_field_space(
    space: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chunk = '{"choices":[{"delta":{"content":"hi"}}]}'
    stream = (
        ": keep-alive\r\n\r\n"
        f"data:{space}{chunk}\r\n\r\n"
        f"data:{space}[DONE]\r\n\r\n"
        'data: {"choices":[{"delta":{"content":"after done"}}]}\r\n\r\n'
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, text=stream, headers={"Content-Type": "text/event-stream"}
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
        provider = OpenAIProvider(api_key="mock-key", base_url="http://upstream.test/v1")
        request = ChatRequest(
            model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}], stream=True
        )

        assert [frame async for frame in provider.chat_stream(request)] == [chunk]


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
@pytest.mark.parametrize(
    ("prefix", "content_type"),
    [
        (b"", "text/event-stream"),
        (BOM_UTF8, "text/event-stream"),
        (b"", "text/event-stream; charset=iso-8859-1"),
    ],
    ids=["utf8", "utf8-bom", "mismatched-charset"],
)
@pytest.mark.parametrize(
    "tail",
    ["data: [DONE]\n\ndata: after done\n\n", "data: incomplete event\n"],
    ids=["done", "incomplete"],
)
def test_chat_stream_preserves_multiline_event(
    server: str, prefix: bytes, content_type: str, tail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = (
        "\r\n".join(
            [
                'data: {"choices":[',
                ": keep-alive",
                'data:{"delta":{"content":"caf\u00e9"}}]}',
                "",
                "",
            ]
        )
        + tail
    )
    expected_frame = 'data: {"choices":[\ndata: {"delta":{"content":"caf\u00e9"}}]}\n\n'
    done_frame = "data: [DONE]\n\n"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, content=prefix + stream.encode("utf-8"), headers={"Content-Type": content_type}
        )
    )
    upstream_client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: upstream_client)
    monkeypatch.setenv("OPENAI_API_KEY", "mock-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://upstream.test/v1")
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    auth = "Bearer sk-root-change-me"

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions", json=body, headers={"Authorization": auth}
            )
        assert response.status_code == 200
        assert response.text == expected_frame + done_frame
    else:
        envelope = handle_chat_stream(body, auth, "opengateway.providers.openai")
        assert envelope["status"] == 200
        handle = envelope["handle"]
        assert handle.next_chunk(2.0) == (0, expected_frame)
        assert handle.next_chunk(2.0) == (0, done_frame)
        assert handle.next_chunk(2.0) == (2, "")
