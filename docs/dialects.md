# Multi-dialect API surface

OpenGateway serves four client dialects over one model catalogue and one
provider routing stack (ADR-004):

| Dialect | Endpoints | Authentication |
|---|---|---|
| OpenAI Chat Completions | `POST /v1/chat/completions` | `Authorization: Bearer <key>` |
| OpenAI Responses | `POST /v1/responses` | `Authorization: Bearer <key>` only |
| Anthropic Messages | `POST /v1/messages`, `POST /v1/messages/count_tokens` | `x-api-key` or `Authorization: Bearer`; if both are present they must match |
| Gemini GenerateContent | `POST /v1/models/{model}:generateContent`, `:streamGenerateContent?alt=sse`, `:countTokens`, limited Files endpoints | `x-goog-api-key` only; sending `Authorization` as well is rejected |

Authentication always runs before body parsing. Each dialect returns errors
in its native envelope with the same stable `error.code` taxonomy described
in [docs/errors.md](errors.md):

- OpenAI Chat Completions and Responses: `{"error": {"message", "type", "param", "code"}}`
- Anthropic: `{"type": "error", "error": {"type", "message", "code"}, "request_id"}`
- Gemini: `{"error": {"code": <http status>, "message", "status", "details"}}`
  with the gateway code in `details[0].reason`.

Traces, token accounting, per-key rate limits, USD cost caps, provider
credentials, model allow-lists, fallback and fidelity negotiation are shared
by every dialect. `x-og-provider`, `x-og-provider-order`,
`x-og-max-attempts` and `x-og-fidelity` work everywhere.

Dialect routes also honour control-plane workspace policy
(`model_allowlist`, `provider_allowlist`, pause/archive state), synthetic
routing-strategy router model IDs (ADR-007 / issue #134) and the shared
provider failover attempt cap. Response traces carry the key's
`workspace_id` when the calling key belongs to a workspace.

## OpenAI Responses (`POST /v1/responses`)

Supported request fields:

- `model`, `input` (string or item array: messages, `function_call`,
  `function_call_output`, reasoning items), `instructions`
- `tools` (function tools and `web_search` / `web_search_preview`), `tool_choice`
- `reasoning` (mapped to the provider's reasoning effort), `max_output_tokens`
- `text.format` (`text`, `json_object`, `json_schema`, `grammar` when the
  route supports structured output)
- `stream`, `store`, `previous_response_id`, `temperature`, `top_p`,
  `parallel_tool_calls`, `metadata`, `truncation`, `user`, `service_tier`

Non-streaming responses use the Responses `response` object
(`id`, `object: "response"`, `status`, `output` items, `usage` with
`input_tokens` / `output_tokens`). Function calls are returned as
`function_call` output items with `call_id`, `name` and `arguments`.

### Streaming

`stream: true` returns SSE frames with explicit event names and `data:`
JSON payloads. The lifecycle is:

1. `response.created`
2. `response.in_progress`
3. `response.output_item.added`
4. `response.content_part.added`
5. `response.output_text.delta` (repeated)
6. `response.output_text.done`
7. `response.content_part.done`
8. `response.output_item.done`
9. `response.completed` (or `response.incomplete` / `response.failed`)

There is **no** `data: [DONE]` sentinel. Tool call streams emit
`response.function_call_arguments.delta` / `.done`. A mid-stream failure emits
the Responses error event:

```text
event: error
data: {"type":"error","code":"upstream_error","message":"upstream provider error","param":null}
```

### Stored responses and `previous_response_id`

Responses are stored by default and can be continued by passing
`previous_response_id`. Storage is scoped to the authenticating key and
expires after a configurable TTL:

| Variable | Default | Meaning |
|---|---|---|
| `RESPONSE_STORE_TTL_SECONDS` | `86400` | TTL for stored response state (aliases: `RESPONSES_STORE_TTL_SECONDS`, `RESPONSE_TTL_SECONDS`). |
| `RESPONSE_STORE_PATH` | `.opengateway/responses.sqlite3` | Embedded SQLite store used when neither Redis nor Postgres is configured. |
| `RESPONSE_STORE` | `auto` | Backend override: `auto`, `redis`, `postgres` or `sqlite`. |

When `REDIS_URL` is configured responses are stored in Redis with native TTL;
otherwise when `DATABASE_URL` is configured they use a shared Postgres
`response_store` table; otherwise the embedded SQLite file is used. An
unknown or expired `previous_response_id` returns `404 not_found`. A store
failure returns `503 continuation_unavailable`.

`store: false` stores nothing, so that response ID cannot be continued. The
Responses API stored-response management endpoints (`GET`/`DELETE
/v1/responses/{id}`, `/v1/responses/{id}/input_items`) are not supported and
return `404 not_found` in the OpenAI envelope.

Example:

```bash
curl -s http://localhost:8080/v1/responses \
  -H "Authorization: Bearer $ROOT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"openai/gpt-4o-mini","input":"Say hi"}'
```

## Anthropic Messages (`POST /v1/messages`)

### Authentication and headers

Send either `x-api-key: <key>` or `Authorization: Bearer <key>`. If both are
present they must be identical or the request fails with `401
invalid_api_key`. The accepted version headers are:

```http
anthropic-version: 2023-06-01
anthropic-version: 2026-10-21
```

Current Anthropic SDKs send `2026-10-21`. The gateway treats both versions the
same way, so it does not apply the extra rejections Anthropic added in
`2026-10-21` (sampling parameters, `document` blocks in assistant messages and
`citations` in user text blocks). Requests forwarded to Anthropic are sent as
`2023-06-01`.

Missing or other versions return `400 invalid_request`. `anthropic-beta` is
validated as a comma-separated list of beta tokens and forwarded to the
selected provider. Malformed tokens return `400 invalid_request`.

### Request fields

`model`, `messages` (`role`: `user` or `assistant`; content text, image,
document, `tool_use`, `tool_result`, thinking blocks), `max_tokens`, `system`
(string or text blocks), `temperature`, `top_p`, `top_k`, `stop_sequences`,
`stream`, `tools`, `tool_choice`, `thinking`, `output_config`, `metadata`,
`service_tier`.

Unknown roles, block types, tools, tool choices and versions return `400
invalid_request` with the Anthropic error envelope. `thinking` is
translated to provider reasoning effort, `output_config.format` to structured
output, and `stop_sequences` to the provider stop parameter.

Non-streaming responses use the Anthropic `message` shape with `content`
blocks (`text` / `tool_use`), `stop_reason` (`end_turn`, `max_tokens`,
`tool_use`, `stop_sequence`) and `usage.input_tokens` / `usage.output_tokens`.

Streaming uses the Anthropic event lifecycle:

`message_start` → `content_block_start` → `content_block_delta`
(`text_delta` / `input_json_delta`) → `content_block_stop` →
`message_delta` → `message_stop`.

Stream failures and structured-output failures emit `event: error` with the
Anthropic error body and gateway code.

Example:

```bash
curl -s http://localhost:8080/v1/messages \
  -H "x-api-key: $ROOT_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "anthropic/claude-3-5-sonnet",
    "max_tokens": 256,
    "messages": [{"role": "user", "content": "Hello"}]
  }'
```

### `count_tokens`

`POST /v1/messages/count_tokens` accepts the same request fields (with
`max_tokens` optional) and returns `{"input_tokens": <estimate>}` using the
shared `chars / 4` estimator over messages, system text and tools. It
authenticates, validates headers and request shape, applies model access and
fidelity checks, and consumes the key's RPM limit, but does **not** call an
upstream provider or spend token/USD budget.

## Gemini GenerateContent

### SDK configuration

Configure the Google GenAI SDK base URL to the gateway root and API version
to `v1` (for example with `http_options={"base_url": "http://localhost:8080",
"api_version": "v1"}`), and pass the gateway key as `x-goog-api-key`. Files
uploads use the `/upload/v1beta/files` and `/v1/files` paths documented below.

### Endpoints

- `POST /v1/models/{model}:generateContent`
- `POST /v1/models/{model}:streamGenerateContent?alt=sse`
- `POST /v1/models/{model}:countTokens`

`{model}` supports literal `/` and a single-encoded `%2F` (for example
`openai/gpt-4o-mini` or `openai%2Fgpt-4o-mini`). Double encoding (`%252F`),
mixed encoded/literal slashes, trailing/empty segments and dot segments
(`.`, `..`, encoded or literal) are rejected with `400 INVALID_ARGUMENT`.

Only `x-goog-api-key` is accepted; a request carrying `Authorization` is
rejected. `GET /v1/models` returns a Gemini-shaped `{"models": [...]}` listing
when authenticated with `x-goog-api-key`, and keeps the OpenAI-shaped
`{"object":"list","data":[...]}` listing for Bearer keys. Unsupported query
parameters, model methods, fields and endpoints return errors in Google's
`{"error": {"code", "message", "status", "details"}}` envelope, with 404 for
unsupported endpoints/methods.

### Request fields

- `contents`: non-empty list of `{role: "user"|"model", parts}`. Parts support
  `text`, `inlineData` (images/data URLs), `fileData`, `functionCall` and
  `functionResponse`.
- `systemInstruction`, `generationConfig` (`temperature`, `topP`, `topK`,
  `candidateCount` = 1, `maxOutputTokens`, `stopSequences`, `responseMimeType`,
  `responseSchema` / `responseJsonSchema`, `presencePenalty`,
  `frequencyPenalty`, `seed`, `thinkingConfig`), `safetySettings`
- `tools`: `functionDeclarations` and documented built-in tools
  (`googleSearch` maps to the gateway web-search capability; `codeExecution`
  and `urlContext` are validated and accepted)
- `toolConfig.functionCallingConfig` (`mode`: `AUTO`/`ANY`/`NONE`,
  `allowedFunctionNames`)

Responses use the Gemini `candidates[].content.parts` shape with
`finishReason` (`STOP`, `MAX_TOKENS`, `SAFETY`) and `usageMetadata`
(`promptTokenCount`, `candidatesTokenCount`, `totalTokenCount`). Streaming
returns `data: <GenerateContentResponse JSON>` SSE frames (no `[DONE]`); a
mid-stream error is a `data:` frame carrying the Google error object.

`countTokens` returns `{"totalTokens": <estimate>}` without an upstream call
or budget spend, consuming the key rate limit like the Anthropic count route.

Example:

```bash
curl -s "http://localhost:8080/v1/models/openai/gpt-4o-mini:generateContent" \
  -H "x-goog-api-key: $ROOT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"Hello"}]}]}'
```

### Files API

The limited Files API is scoped per authenticating key:

- `POST /upload/v1beta/files?uploadType=multipart` (or `uploadType=media`)
  accepts `multipart/related` / `multipart/form-data` with a JSON metadata
  part and a file part, raw media bytes, or a JSON metadata body with base64
  `data`. It returns `{"file": {...}}` with a `name` such as
  `files/file-<id>`. Resumable uploads are not supported and return `400`.
- `GET /v1/files` lists the key's files.
- `GET /v1/files/{name}` returns the file resource.
- `DELETE /v1/files/{name}` deletes it.

Limits are configurable by environment variable and enforced per key:

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_FILES_MAX_FILE_BYTES` | `20971520` (20 MiB) | Maximum size of one uploaded file. |
| `GEMINI_FILES_MAX_BYTES` | `104857600` (100 MiB) | Maximum total stored bytes per key. |
| `GEMINI_FILES_MAX_COUNT` | `100` | Maximum number of stored files per key. |

Over-limit uploads return `400 INVALID_ARGUMENT` in the Google error envelope.
Files are held in process memory for this limited API and are not forwarded
to upstream providers; use them for SDK compatibility and small assets.

## Fidelity across dialects

Dialect fields map onto the shared capability table and fidelity policy in
[docs/fidelity.md](fidelity.md). For example:

- Responses `reasoning`, Anthropic `thinking` and Gemini
  `generationConfig.thinkingConfig` require route capability `reasoning`.
- Responses `text.format`, Anthropic `output_config` and Gemini
  `generationConfig.responseSchema` require `structured_output`.
- Responses `tools` / `web_search`, Anthropic `tools` and Gemini `tools` /
  `googleSearch` require `tools` / `web_search`.
- Responses `max_output_tokens`, Anthropic `max_tokens` and Gemini
  `generationConfig.maxOutputTokens` are clamped by `max_output_tokens`.

Under `x-og-fidelity: strict` unsupported fields return `422 unsupported`
naming the caller's field; under `best_effort` they are dropped or
approximated and listed in `x-og-degradation`.

## Server parity

Both the FastAPI dev server and the Mojo binary delegate dialect handling to
the same Python bridge/pipeline (`opengateway.dialects.*`,
`opengateway.mojo_bridge.dialects`). The Mojo AppShell routes the new paths
through `handle_http_request_mojo`, including streaming responses via the
same bounded queue `StreamHandle` mechanism as Chat Completions.
