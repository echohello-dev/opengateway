import httpx
import pytest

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
