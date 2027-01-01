# Fidelity negotiation and degradation reporting

Cross-provider translation can drop or approximate fields. OpenGateway
makes that explicit with the `x-og-fidelity` request header (ADR-004 §5).

| Header value | Behaviour |
|---|---|
| `best_effort` (default) | Drop or approximate fields the selected route cannot honour when it is safe to do so, then report each change in the `x-og-degradation` response header. |
| `strict` | Refuse the request with `422 unsupported` naming the unsupported field before any provider call. |

The header is optional. An unknown value returns `400 invalid_request`
with code `invalid_request` (message names `x-og-fidelity`). Header names
are case-insensitive as usual; the value is trimmed and matched
case-insensitively.

## Capability metadata

Each model/provider route has capabilities for the Chat Completions
dialect:

| Capability | Meaning |
|---|---|
| `tools` | `tools`, `functions`, `tool_choice`, `function_call`, `parallel_tool_calls` |
| `structured_output` | `response_format` with `json_object` or `json_schema` |
| `reasoning` | `reasoning_effort`, `reasoning`, `reasoning_budget`, `reasoning_max_tokens`, `thinking`, `thinking_budget` |
| `images` | `image_url` / `input_image` / `image` message content parts |
| `files` | `file` / `input_file` / `file_url` message content parts and a top-level `files` field |
| `web_search` | `web_search`, `web_search_options`, and `web_search` / `web_search_preview` tool entries |
| `streaming` | `stream: true` |
| `context_window` | Estimated prompt token ceiling (`chars / 4` estimate) |
| `max_output_tokens` | Ceiling for `max_tokens` / `max_completion_tokens` |

Built-in profiles cover the shipped adapters:

- **OpenAI** (`gpt-*`, `openai/*`): tools, structured output, images and
  streaming for modern models; legacy `gpt-4` and `gpt-3.5` do not
  advertise structured output or images. Reasoning is enabled for
  `o1`/`o3`/`o4`/`gpt-5`; web search for `*search*` models; files are not
  advertised on Chat Completions.
- **Anthropic** (`claude-*`, `anthropic/*`): tools, images, files and
  streaming; structured output is not advertised on the OpenAI-compatible
  endpoint. Reasoning is enabled for Claude 3.7 and newer families.
- **Custom/unknown adapters**: permissive defaults so adding a provider
  does not break existing requests. Narrow them per route.

Pin overrides in `ROUTES_JSON` under `capabilities`:

```bash
ROUTES_JSON='[
  {
    "model": "local-writer",
    "primary": "my.provider",
    "capabilities": {
      "tools": false,
      "structured_output": false,
      "reasoning": false,
      "web_search": false,
      "context_window": 32000,
      "max_output_tokens": 2048
    }
  }
]'
```

## Strict mode

With `x-og-fidelity: strict`, an unsupported field is refused before
provider dispatch (and before upstream SSE headers are written for
streaming requests):

```bash
curl -s -X POST http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $ROOT_KEY" \
  -H "Content-Type: application/json" \
  -H "x-og-fidelity: strict" \
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hi"}],
    "reasoning_effort": "high"
  }'
```

```json
{
  "error": {
    "message": "field 'reasoning_effort' is not supported by this route: reasoning_not_supported",
    "type": "invalid_request_error",
    "param": "reasoning_effort",
    "code": "unsupported"
  }
}
```

HTTP status is `422`; `error.param` and the message both name the field.

Some fields cannot be degraded safely and are refused under both policies:

- `stream` when the route does not support streaming.
- Image or file content parts when the route lacks `images` / `files`.
- A prompt whose estimated token count exceeds `context_window`
  (`param: "messages"`).

## Best-effort mode and the degradation report

With `best_effort` (the default), drop or approximate supported fields and
return a JSON report in the `x-og-degradation` response header. The header
is omitted when nothing was degraded. It is also sent on streaming
responses (before the SSE body starts) and on successful responses from
both the FastAPI and Mojo servers.

Example: `gpt-4o-mini` has no reasoning controls. A request with
`reasoning_effort: "high"` succeeds without that field and returns:

```http
x-og-degradation: {"policy":"best_effort","degraded":true,"changes":[{"field":"reasoning_effort","requested":"high","effective":null,"action":"dropped","reason":"reasoning_not_supported"}]}
```

Pretty-printed, the report is:

```json
{
  "policy": "best_effort",
  "degraded": true,
  "changes": [
    {
      "field": "reasoning_effort",
      "requested": "high",
      "effective": null,
      "action": "dropped",
      "reason": "reasoning_not_supported"
    }
  ]
}
```

Each change has:

| Key | Meaning |
|---|---|
| `field` | Request field that changed (message paths include indexes, e.g. `messages[0].content[1].image_url` is refused rather than changed). |
| `requested` | Value the caller sent. |
| `effective` | Value dispatched to the provider (`null` when dropped). |
| `action` | `dropped` or `approximated`. |
| `reason` | Stable snake_case reason such as `tools_not_supported`, `structured_output_not_supported`, `reasoning_not_supported`, `web_search_not_supported`, `max_output_tokens_exceeded`, `context_window_exceeded`. |

Fields are removed from the upstream payload when dropped. Approximations
clamp values, e.g. `max_tokens: 100000` becomes `max_tokens: 16384` with
`"action":"approximated"` when the route's output ceiling is 16384.

The report never includes message content or prompt text.

## Structured-output enforcement

Client-supplied `json_schema` definitions are bounded before dispatch:
maximum depth 32, maximum 1000 schema nodes, and regex `pattern` values are
limited to 256 characters with nested/alternating quantified groups
rejected to avoid catastrophic backtracking. Invalid/unsafe schemas return
`400 invalid_request`. Capability negotiation intersects the primary and
fallback targets, so a failover request is not forwarded with features the
fallback cannot honour.

When `response_format` requests `json_object` or `json_schema` and the
route supports structured output, the gateway validates the model output:

- `json_object`: response content must be a JSON object.
- `json_schema`: response content must parse as JSON and satisfy the
  supplied schema (common JSON Schema keywords: `type`, `required`,
  `properties`, `additionalProperties`, `items`, `enum`, `const`,
  `anyOf`/`oneOf`/`allOf`, string/number bounds).

A non-streaming failure returns `502 structured_output_failed` with the
`x-og-structured-output: failed` response header and
`error.param: "response_format"`. A streaming failure keeps the text
already sent, ends with the Chat Completions error frame carrying
`code: "structured_output_failed"`, and then `data: [DONE]`.

If `structured_output` is unsupported by the route, `strict` refuses
`response_format` with `422 unsupported`; `best_effort` drops it, reports
it in `x-og-degradation`, and therefore does not enforce the schema.

## Token counting routes

The same capability and fidelity checks run for Anthropic
`POST /v1/messages/count_tokens` and Gemini `:countTokens` estimates.
`opengateway.fidelity.negotiate_request` is the shared pre-dispatch helper
and `capabilities_for(model, provider_module, dialect=...)` is the shared
capability lookup. Dialect field names are preserved in strict refusals and
`x-og-degradation` reports via the shared `field_map` (for example
`reasoning` → provider reasoning effort, `thinking` → reasoning,
`generationConfig.thinkingConfig` → reasoning).

## Dialect field mapping

The Responses, Anthropic and Gemini adapters all translate into the shared
Chat Completions canonical request before fidelity negotiation, so the same
capability table and structured-output enforcement apply. See
[docs/dialects.md](dialects.md) for the per-dialect request fields and
mappings.
