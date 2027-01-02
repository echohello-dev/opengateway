"""Mock OpenAI SSE upstream for local e2e validation.

Serves POST /v1/chat/completions as a chunked text/event-stream with a
small delay between frames so the client-side streaming behaviour is
observable end-to-end.

A model whose name contains ``midstream-fail`` streams one frame and
then drops the connection without the chunked terminator, so tests can
exercise the gateway's in-stream error event (issue #127). ``DELAY_S``
can be set to 0 by in-process tests.

For SDK tests, unary requests that declare ``tools`` return a deterministic
tool call until a ``tool`` result message is present (then return
``tool:<content>``), streaming requests that declare ``tools`` stream the
same call as argument fragments, and requests asking for structured output return a small
JSON object. Default text and streaming behaviour are unchanged.
"""

from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKENS = ["Hello", ", streaming", " world", "!"]
DELAY_S = 0.25


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")

        if body.get("model") == "gpt-rejected":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if not body.get("stream"):
            model = body.get("model", "gpt-4")
            messages = body.get("messages") or []
            tools = body.get("tools") or []
            tool_result = next(
                (
                    message
                    for message in messages
                    if isinstance(message, dict) and message.get("role") == "tool"
                ),
                None,
            )
            response_format = body.get("response_format")
            structured = isinstance(response_format, dict) and response_format.get("type") in {
                "json_object",
                "json_schema",
            }
            message: dict[str, object] = {
                "role": "assistant",
                "content": "".join(TOKENS),
            }
            finish_reason = "stop"
            if tools and tool_result is None:
                first_tool = next(
                    (tool for tool in tools if isinstance(tool, dict)),
                    {},
                )
                function = first_tool.get("function")
                fn = function if isinstance(function, dict) else first_tool
                name = str(fn.get("name") or "tool")
                parameters = fn.get("parameters")
                properties = parameters.get("properties") if isinstance(parameters, dict) else None
                arguments = (
                    json.dumps({"city": "Sydney"})
                    if isinstance(properties, dict) and "city" in properties
                    else "{}"
                )
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_mock_1",
                            "type": "function",
                            "function": {"name": name, "arguments": arguments},
                        }
                    ],
                }
                finish_reason = "tool_calls"
            elif tools and tool_result is not None:
                message["content"] = f"tool:{tool_result.get('content', '')}"
            elif structured:
                message["content"] = json.dumps({"name": "Ada", "age": 36})
            payload = {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": len(TOKENS),
                    "total_tokens": 1 + len(TOKENS),
                },
            }
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def frame(obj: dict) -> bytes:
            payload = f"data: {json.dumps(obj)}\n\n".encode()
            return f"{len(payload):x}\r\n".encode() + payload + b"\r\n"

        fail_mid_stream = "midstream-fail" in str(body.get("model", ""))
        deltas: list[dict[str, object]] = [{"content": token} for token in TOKENS]
        finish_reason = None
        if body.get("tools") and not any(
            m.get("role") == "tool" for m in body.get("messages") or []
        ):
            name = body["tools"][0]["function"]["name"]
            first = {
                "index": 0,
                "id": "call_mock_1",
                "type": "function",
                "function": {"name": name, "arguments": '{"city":'},
            }
            rest = {"index": 0, "function": {"arguments": ' "Sydney"}'}}
            deltas = [{"tool_calls": [first]}, {"tool_calls": [rest]}]
            finish_reason = "tool_calls"
        for index, delta in enumerate(deltas):
            chunk = {
                "id": "chatcmpl-mock",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": body.get("model", "gpt-4"),
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish_reason if index == len(deltas) - 1 else None,
                    }
                ],
            }
            self.wfile.write(frame(chunk))
            self.wfile.flush()
            if fail_mid_stream:
                # Truncated chunked body: the client sees a protocol error.
                self.close_connection = True
                return
            time.sleep(DELAY_S)

        done = b"data: [DONE]\n\n"
        self.wfile.write(f"{len(done):x}\r\n".encode() + done + b"\r\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def log_message(self, fmt: str, *args: object) -> None:
        pass


if __name__ == "__main__":
    PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9100
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"mock upstream on 127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
