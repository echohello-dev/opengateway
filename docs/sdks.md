# Client SDKs (TypeScript, Python, Rust)

First-party SDKs ship under [`sdk/`](../sdk/) for the three languages most
applications use (ADR-011). All three implement the same documented contract
against the gateway's four dialects (ADR-004), error taxonomy (ADR-005),
model catalogue/routing (ADR-006/007) and preference headers.

| Language | Package | Path |
|---|---|---|
| TypeScript | `@opengateway/sdk` | [`sdk/typescript`](../sdk/typescript) |
| Python | `opengateway-sdk` | [`sdk/python`](../sdk/python) |
| Rust | `opengateway-sdk` | [`sdk/rust`](../sdk/rust) |

The packages are versioned in lockstep with the gateway (`0.1.0` now).
`scripts/check_sdk_versions.py` fails CI when the manifests drift, and
[`.github/workflows/sdk-publish.yml`](../.github/workflows/sdk-publish.yml)
builds and publishes Python (PyPI trusted publisher), npm and crates.io on a
GitHub Release or manual dispatch.

## Two layers

### High-level `Router`

One model ID works across dialects and across modes. Switching from direct
providers to the gateway changes only constructor options:

```python
from opengateway_sdk import Router, Request

# Gateway mode — gateway API key only; model catalogue ID
router = Router(
    "openai/gpt-4o-mini",
    mode="gateway",
    base_url="http://localhost:8080",
    gateway_api_key="sk-og-...",
)

# Direct provider mode — provider key only; same model ID and request code
# router = Router(
#     "openai/gpt-4o-mini",
#     mode="direct",
#     provider="openai",          # openai | anthropic | google | openai-compatible | local
#     provider_api_key="sk-...",
# )

reply = router.chat(Request.from_prompt("Say hi"))
```

Constructor validation keeps the modes separate: gateway mode rejects
`provider_api_key` and requires `gateway_api_key`; direct mode rejects
`gateway_api_key` and requires the provider key for hosted providers
(`openai-compatible` and `local` need a base URL instead; local keys are
optional).

The four dialect methods on one router:

| Method | Gateway endpoint | Direct provider endpoint |
|---|---|---|
| `chat` / `stream_chat` | `POST /v1/chat/completions` | OpenAI/compatible/local `/chat/completions` |
| `responses` / `stream_responses` | `POST /v1/responses` | OpenAI `/responses` |
| `messages` / `stream_messages` | `POST /v1/messages` | Anthropic `/v1/messages` |
| `generate_content` / `stream_generate_content` | `POST /v1/models/{model}:generateContent` | Google `/v1beta/models/{model}:generateContent` |

Authentication headers follow each dialect exactly: Bearer for OpenAI,
`x-api-key` + `anthropic-version: 2023-06-01` for Anthropic, and
`x-goog-api-key` for Gemini (no `Authorization`).

### Lower-level `CoreRouter`

User-defined ordered routes with provider clients `OpenAIClient`,
`AnthropicClient`, `GoogleClient`, `OpenAICompatibleClient` and
`LocalClient`. A route pairs a client with a model and optional capability
overrides. Routes are attempted in order; retryable failures retry on the
same route up to the configured attempts, then move to the next route.

Hooks (`before_request`, `after_response`, `on_error`, `after_attempt`) are
trusted in-process callbacks. Observers and sinks (`MemorySink`,
`JsonlSink`, callables) receive **metadata events only** — route, provider,
model, dialect, attempt, status, gateway code, retryability, duration, token
usage and safe gateway metadata — never prompt text or message content.

## Features

### Streaming

Each dialect has a streaming parser for its wire format:

- OpenAI Chat: `data:` chunks, `[DONE]`, mid-stream error frame.
- OpenAI Responses: named events (`response.output_text.delta`,
  `response.function_call_arguments.delta`, `response.completed`, ...),
  `event: error` on failure, no `[DONE]`.
- Anthropic Messages: `message_start` → `content_block_*` → `message_delta`
  → `message_stop`, `event: error` on failure.
- Gemini: `data:` `GenerateContentResponse` frames with `usageMetadata`
  and Google error objects.

Normalised events: `text_delta`, `thinking_delta`, `tool_call_delta`,
`usage`, `done`. A mid-stream error frame raises the typed `GatewayError`
(for example `upstream_error`); it never disguises itself as success.

### Structured output with typed parsing

`structured(request, schema, parser)` converts the schema to the dialect's
native field (`response_format`, `text.format`, `output_config.format`,
`generationConfig.responseSchema`) and parses the response:

- Python: `parser` callable receives the JSON value (for example builds a
  dataclass).
- TypeScript: `structured<T>(..., { parser })` generic typed result.
- Rust: `structured<T: DeserializeOwned>(...)` or `structured_with(...)`.

Invalid JSON or a parser/deserialization failure raises a typed
`StructuredOutputParseError` / `OpenGatewayError::StructuredOutputParse`
with code `structured_output_failed` and `retryable: false`.

### Tool loop helper

`tool_loop(request, handlers, max_iterations=8)` sends the request with
tools, executes local handlers for each returned tool call, appends assistant
tool-call and tool-result messages in the canonical shape, and repeats until
the model answers without tool calls (or raises after the iteration cap).
Tool definitions and results are translated per dialect (`tools` /
`tool_calls`, Responses `function_call` / `function_call_output`, Anthropic
`tool_use` / `tool_result`, Gemini `functionDeclarations` /
`functionCall` / `functionResponse`).

### Conversations and batch jobs

`Conversation` keeps canonical multi-turn history client-side and works
against any dialect. `send()` appends the user message, calls the router,
appends the assistant reply; `fork()` copies history; `clear()` resets it.

`batch(requests, concurrency=..., raise_errors=...)` runs a client-side list
of requests and returns ordered `BatchItem`s with per-item response/error.
`raise_errors` fails fast on the first error.

### Model listing, limits and gateway headers

Gateway mode adds:

- `list_models(dialect?)` → `GET /v1/models` (OpenAI-shaped for Bearer,
  Gemini-shaped when the dialect is `gemini` using `x-goog-api-key`).
- `get_model(id, dialect?)` → `GET /v1/models/{id}`.
- `limits()` → `GET /v1/limits`.

Every `Completion` and stream `done` event carries parsed gateway headers:
request id, `x-og-budget-remaining-usd` / `limit` / `scope` / `window` /
`reset`, parsed `x-og-degradation`, `x-og-model-trust`,
`x-og-available-providers`, `x-og-structured-output`, and error/retry
headers.

### Typed errors

`GatewayError` exposes:

- `status` (HTTP status for transport/SDK compatibility)
- `code` (stable snake_case gateway code from ADR-005)
- `type`, `param`, `request_id`
- `retryable` (from `x-should-retry` or the ADR-005 table)
- `retry_after_seconds` (from `retry-after-ms` / `retry-after`)
- `limit` (for `402 budget_exceeded`)
- `provider`, `provider_details` (provider/envelope detail, available
  providers, model trust, degradation, Gemini `details`)
- raw `headers` and `body`.

All four dialect error envelopes are decoded (OpenAI/Responses `error.code`,
Anthropic `error.code`, Gemini `details[0].reason`), with
`x-og-error-code` taking precedence. `AllRoutesFailedError.attempts` carries
every `AttemptFailure` (route, provider, model, dialect, attempt, error,
`dispatched` flag) for the core router.

## Retry policy

```text
max_attempts: 3 (attempts per route, including the first)
base_delay: 250ms
max_delay: 8s
jitter: 25% (±)
max_elapsed: 30s (overall retry deadline per request)
```

- Only retryable failures retry: the ADR-005 table (`rate_limited`,
  `provider_unavailable`, `invalid_upstream_response`, `provider_timeout`,
  `limits_unavailable`, `continuation_unavailable`, `internal_error`,
  `upstream_error`) or a transport error. `x-should-retry: false` stops
  retries even if the code/status would otherwise retry.
- Backoff for retry `n` is `min(8s, 250ms * 2^(n-1))` with multiplicative
  jitter in `[0.75, 1.25]`, capped at 8s.
- `retry-after-ms` / `retry-after` is honoured verbatim (no jitter), taking
  precedence over computed backoff.
- The overall retry deadline (`max_elapsed_s` / `maxElapsedMs` /
  `max_elapsed_ms`, default 30s) is checked before sleeping. If the
  requested wait exceeds the remaining budget, the SDK does not sleep or
  retry again; it surfaces the retryable error with its
  `retry_after`/timing metadata preserved. Router retry timing can be
  driven by an injectable clock and sleeper for deterministic tests.
- Non-retryable errors (`budget_exceeded`, `price_unavailable`,
  `invalid_request`, `model_not_found`, `unsupported`, configuration errors,
  ...) never retry; the core router moves to the next route.
- **Streams get one attempt per route.** A failure before any output falls
  back to the next route; a failure after output has been yielded is
  surfaced immediately and never switches providers mid-stream.
- When every route fails, `AllRoutesFailedError` carries all per-attempt
  failures. The high-level `Router` (single route) surfaces the underlying
  `GatewayError` directly.

## Capability declarations

`Capabilities` declares `streaming`, `tools`, `structured_output`,
`reasoning`, `images`, `files` and `web_search`. Before dispatch the router
infers required capabilities from the canonical request and checks the
route's declaration. A missing capability skips the route with **no network
call**, records an `AttemptFailure` with code `unsupported` and
`dispatched: false`, emits a `route_skipped` observer event, and tries the
next route. If no route can serve the request, `AllRoutesFailedError`
carries the unsupported attempts. Direct-mode `Router` calls to a dialect
the provider client does not speak raise a typed `unsupported` error before
dispatch.

## Package metadata and publishing

- Python: `sdk/python/pyproject.toml` (`opengateway-sdk`), tests with
  pytest + ruff + mypy.
- TypeScript: `sdk/typescript/package.json` (`@opengateway/sdk`, ESM/CJS
  CommonJS output, types), tests with Node's built-in `node:test` after
  `tsc`; zero runtime dependencies.
- Rust: `sdk/rust/Cargo.toml` (`opengateway-sdk`), blocking `ureq` + Rustls
  transport, injectable `Transport` trait for tests.

Publishing workflow: `.github/workflows/sdk-publish.yml` runs on GitHub
Release published or manual dispatch. It verifies SDK package versions match
the gateway manifest and publishes to PyPI (trusted
publisher), npm (`NPM_TOKEN`) and crates.io (`CARGO_REGISTRY_TOKEN`).
Registry credentials/trusted-publisher setup are deployment follow-ups, not
code changes.
