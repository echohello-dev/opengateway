# OpenGateway Python SDK

Official Python client for OpenGateway's four dialects (OpenAI Chat
Completions, OpenAI Responses, Anthropic Messages and Gemini
GenerateContent), plus a lower-level ordered-route router.

## Install

```bash
pip install opengateway-sdk
```

## Router: gateway mode vs direct-provider mode

The same model ID and request code work in both modes. Only constructor
options change; gateway mode accepts a gateway API key only, direct mode
accepts provider keys only.

```python
from opengateway_sdk import Router, Message, Request

# Gateway mode: one gateway key, model catalogue IDs
router = Router(
    "openai/gpt-4o-mini",
    mode="gateway",
    base_url="http://localhost:8080",
    gateway_api_key="sk-og-...",
)

# Direct provider mode: provider key, no gateway
# router = Router(
#     "openai/gpt-4o-mini",
#     mode="direct",
#     provider="openai",                # openai | anthropic | google | openai-compatible | local
#     provider_api_key="sk-...",
# )

reply = router.chat(Request.from_prompt("Say hi"))
print(reply.text)
```

All four dialects are available on the same router:

```python
router.chat(Request.from_prompt("hi"))               # POST /v1/chat/completions
router.responses(Request.from_prompt("hi"))          # POST /v1/responses
router.messages(Request.from_prompt("hi"))           # POST /v1/messages
router.generate_content(Request.from_prompt("hi"))   # POST /v1/models/{model}:generateContent
```

Streaming uses the matching `stream_chat`, `stream_responses`,
`stream_messages` and `stream_generate_content` methods. Each yields
`StreamEvent` objects (`text_delta`, `tool_call_delta`, `usage`, `done`).
Streams get one attempt per route.

```python
for event in router.stream_chat(Request.from_prompt("Count to three")):
    if event.type == "text_delta":
        print(event.text, end="")
```

## Structured output with typed parsing

```python
schema = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
    "required": ["name", "age"],
}
result = router.structured(
    Request.from_prompt("Extract the person as JSON"),
    schema=schema,
    parser=lambda data: Person(**data),
)
assert result.data.name == "Ada"
```

Conversions are automatic per dialect: `response_format` / `text.format`
/ `output_config.format` / `generationConfig.responseSchema`. Invalid JSON
or parser failures raise `StructuredOutputParseError` (a typed
`GatewayError` with code `structured_output_failed`).

## Tools and tool loop

```python
from opengateway_sdk import Request, Tool

request = Request(
    messages=[Message(role="user", content="What is the weather in Sydney?")],
    tools=[Tool(
        name="weather",
        description="Get the current weather",
        parameters={
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    )],
)
result = router.tool_loop(
    request,
    {"weather": lambda args: {"temperature_c": 22, "city": args["city"]}},
)
print(result.response.text)
```

## Conversations and batch jobs

```python
from opengateway_sdk import Conversation

conversation = Conversation(router, system="Be concise.")
first = conversation.send("Hello")
second = conversation.send("What did I just say?")
print(second.text, conversation.history())

items = router.batch([Request.from_prompt("one"), Request.from_prompt("two")])
for item in items:
    print(item.index, item.ok, item.response.text if item.ok else item.error)
```

`batch` preserves request order and returns `BatchItem` results with
per-request errors.

## Model listing, limits and gateway headers

```python
models = router.list_models()
for model in models.models:
    print(model["id"], model.get("dialect"), model.get("providers"))

limits = router.limits()
print(limits.data["budgets"], limits.data["rate_limits"])

reply = router.chat(Request.from_prompt("hi"))
print(reply.gateway.budget_remaining_usd)     # x-og-budget-remaining-usd
print(reply.gateway.degradation)               # parsed x-og-degradation JSON
```

## Errors and retries

```python
from opengateway_sdk import GatewayError, RetryPolicy

router = Router(
    "openai/gpt-4o-mini",
    mode="gateway",
    base_url="http://localhost:8080",
    gateway_api_key="sk-...",
    retry_policy=RetryPolicy(
        max_attempts=3,       # attempts per route, including the first
        base_delay_s=0.25,    # 250ms base
        max_delay_s=8.0,      # 8s cap
        jitter=0.25,          # +/-25% jitter
        max_elapsed_s=30.0,   # overall retry deadline
    ),
)

try:
    router.chat(Request.from_prompt("hi"))
except GatewayError as exc:
    print(exc.status, exc.code, exc.param, exc.request_id, exc.provider_details)
```

Retries only happen for retryable failures (`x-should-retry: true` or
the ADR-005 table). `retry-after` / `retry-after-ms` are honoured unless
the wait would exceed `max_elapsed_s`; in that case no retry occurs and
the retryable error is surfaced with its timing metadata intact.
Non-retryable errors such as `budget_exceeded` and `price_unavailable`
are never retried. Provider errors expose `status`, `code`, `type`,
`param`, `request_id`, `limit` and `provider_details`.

## Lower-level core router

```python
from opengateway_sdk import (
    Capabilities, CoreRouter, MemorySink, OpenAICompatibleClient, Route, Router,
)

client = OpenAICompatibleClient(base_url="http://localhost:11434/v1")
router = CoreRouter(
    [
        Route(name="local", client=client, model="llama3", capabilities={"tools": False}),
    ],
    retry_policy=RetryPolicy(max_attempts=2),
    observers=[MemorySink()],
)
```

Routes are tried in order. A route whose capability declaration lacks a
required feature (streaming, tools, structured output, reasoning, images,
files, web search) is skipped before dispatch and recorded as an
unsupported attempt. Provider clients include `OpenAIClient`,
`AnthropicClient`, `GoogleClient`, `OpenAICompatibleClient` and
`LocalClient`.

Hooks (`Hooks(before_request=..., after_response=..., on_error=...)`) are
in-process and trusted. Observers and sinks (`MemorySink`, `JsonlSink`,
callables) receive metadata events only (route, provider, model, dialect,
attempt, status, code, retryability, duration, token usage and safe
gateway metadata) — never prompt text or message content.

`AllRoutesFailedError.attempts` carries every `AttemptFailure` with
route, provider, model, dialect, attempt, error and whether it was
dispatched.
