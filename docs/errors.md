# Errors and retries

Every gateway error carries a stable, snake_case `error.code`. Branch on
the code, not on the HTTP status or the message text. The status is
there for transport and SDK compatibility. Several codes share a status.

This page is the contract from ADR-005 (stable error-code taxonomy and
retry contract). `opengateway/errors.py` holds the source table, and
`tests/test_error_taxonomy.py` fails if this page drifts from it.

## Envelope

Both servers return the OpenAI Chat Completions shape on
`/v1/chat/completions`:

```json
{
  "error": {
    "message": "budget exceeded",
    "type": "insufficient_quota",
    "param": null,
    "code": "budget_exceeded"
  }
}
```

`message` and `type` are unchanged from earlier releases, except where a
status changed (see [Changes from earlier releases](#changes-from-earlier-releases)).
Budget refusals may also include an `error.limit` object; see
[docs/budgets.md](budgets.md#refusal-contract).
`code` is new. `param` is `null` except on `unsupported` (strict fidelity),
where it names the unsupported field, and `structured_output_failed`,
where it is `response_format`.

Every error response also carries `x-og-error-code: <code>`, so a client
can read the code without parsing the body.

### Other dialects

`opengateway/errors.py` builds the native envelopes used by the Responses,
Anthropic Messages and Gemini routes. Each code has the same HTTP status in
every dialect. See [docs/dialects.md](dialects.md) for dialect endpoints and
examples.

| Dialect | Body | Where the code goes |
|---|---|---|
| OpenAI Chat Completions / Responses | `{"error": {"message", "type", "param", "code"}}` | `error.code` |
| Anthropic | `{"type": "error", "error": {"type", "message", "code"}, "request_id"}` | `error.code`. `error.type` is Anthropic's, e.g. `not_found_error`, `billing_error`. |
| Gemini | `{"error": {"code": <http status>, "message", "status", "details"}}` | `details[0].reason` in a `google.rpc.ErrorInfo` with `domain: "opengateway"`. Google clients read `error.code` as the numeric status, so the gateway leaves that field alone. |

## Code table

`Retry` is the value of the `x-should-retry` header on that error.
Rows marked *Reserved* are part of the contract, but no current route
returns them yet. They come with budgets, failover and the extra
dialects.

| Code | Status | Retry | OpenAI `type` | When |
|---|---|---|---|---|
| `invalid_request` | 400 | no | `invalid_request_error` | `model` or `messages` is missing, empty or the wrong shape. |
| `invalid_json` | 400 | no | `invalid_request_error` | The body is empty, is not JSON, or is not a JSON object. |
| `invalid_api_key` | 401 | no | `authentication_error` | The bearer token is missing, malformed, unknown or revoked. |
| `budget_exceeded` | 402 | no | `insufficient_quota` | The key's token budget is spent, a multi-scope budget is exhausted, or its worst-case request cost exceeds the remaining key/person budget. Carries `error.limit` (`scope`, `window`, `resets_at`, plus `limit_usd`/`spent_usd` only for visible key/person budgets). |
| `permission_denied` | 403 | no | `permission_error` | The model is outside the key's allow-list. |
| `guardrail_blocked` | 403 | no | `permission_error` | A configured deterministic input/output guardrail denied the request (or failed closed). |
| `key_disabled` | 403 | no | `permission_error` | The key is disabled or suspended. |
| `key_expired` | 403 | no | `permission_error` | The key has expired. |
| `price_unavailable` | 403 | no | `permission_error` | A refusing budget applies to a model with no known price. Carries `x-should-retry: false`. |
| `model_not_found` | 404 | no | `invalid_request_error` | No route or provider serves the model. |
| `invalid_strategy` | 400 | no | `invalid_request_error` | A routing strategy definition is invalid or unsupported. |
| `not_found` | 404 | no | `invalid_request_error` | No such endpoint. |
| `method_not_allowed` | 405 | no | `invalid_request_error` | The endpoint exists but does not accept this HTTP method. |
| `review_required` | 409 | no | `invalid_request_error` | An operator has to review the request before it runs. Control-plane mutations include a review payload and digest. |
| `email_taken` | 409 | no | `invalid_request_error` | A user or invite with this email already exists. |
| `managed_by_scim` | 409 | no | `invalid_request_error` | The user is managed by SCIM and cannot be changed through manual control-plane operations. |
| `setting_pinned` | 409 | no | `invalid_request_error` | A runtime toggle (for example trace recording) tried to change a setting pinned by the environment. |
| `session_required` | 403 | no | `permission_error` | A sensitive control-plane change needs a signed-in dashboard session; admin keys are refused. |
| `sso_required` | 403 | no | `permission_error` | Local dashboard session sign-in is disabled because SSO is required. Use OIDC SSO or the audited break-glass recovery endpoint. |
| `unsupported` | 422 | no | `invalid_request_error` | The route does not support a requested field (strict fidelity), or the field cannot be degraded safely (streaming, images/files, context overflow). `param` names the field. |
| `provider_not_served` | 422 | no | `invalid_request_error` | No provider allowed by `x-og-provider` can serve the model. Lists available providers in the message and `x-og-available-providers` header. |
| `rate_limited` | 429 | yes | `rate_limit_error` | Per-key RPM, or the server's admission limiter on the Mojo binary. |
| `internal_error` | 500 | yes | `internal_error` | An unexpected gateway failure. |
| `upstream_error` | 502 | yes | `upstream_error` | The upstream provider failed, and so did the fallback if one is set. |
| `upstream_auth_failed` | 502 | no | `upstream_error` | The provider rejected the gateway's credential (401 or 403). |
| `upstream_rate_limited` | 502 | yes | `upstream_error` | The provider rate limited the gateway (429). |
| `upstream_rejected` | 502 | no | `upstream_error` | The provider rejected the request with another 4xx. |
| `upstream_unavailable` | 502 | yes | `upstream_error` | The provider answered with a 5xx, or the connection failed. |
| `upstream_timeout` | 502 | yes | `upstream_error` | The provider did not answer in time. |
| `upstream_invalid_response` | 502 | yes | `upstream_error` | The provider answered with something that was not valid JSON. |
| `invalid_upstream_response` | 502 | yes | `upstream_error` | *Reserved.* The upstream answered with something the gateway could not translate. |
| `structured_output_failed` | 502 | no | `upstream_error` | The response for a requested `response_format` (`json_object` / `json_schema`) was not valid JSON or failed schema enforcement. Carries `x-og-structured-output: failed`. |
| `provider_unavailable` | 503 | yes | `upstream_error` | Every provider for the model is disabled/unavailable. |
| `limits_unavailable` | 503 | yes | `rate_limit_error` | The budget/limit store is unreachable during a pre-dispatch check; the gateway fails closed. |
| `continuation_unavailable` | 503 | yes | `upstream_error` | *Reserved.* The stored conversation state needed to continue is unavailable. |
| `provider_not_configured` | 503 | no | `configuration_error` | The route matched, but that provider has no API key. Message: `no API key configured for provider <module>`. |
| `provider_adapter_missing` | 503 | no | `configuration_error` | The route matched, but the adapter module is not installed. Message: `provider adapter not installed: <module>`. |
| `provider_timeout` | 504 | yes | `upstream_error` | *Reserved.* The upstream provider did not answer in time. |

Upstream failures always use the fixed message `upstream provider error`.
Provider detail goes to the logs only.

`provider_not_configured` (503 `configuration_error`) also covers a configured workload identity principal whose token exchange fails (`workload identity unavailable for provider <module>: ...`) and a stored credential that cannot be decrypted; workload identity never falls back to a stored or environment key. See [docs/provider-credentials.md](provider-credentials.md).

## Retry contract

- **`x-should-retry`** is on every error, `true` or `false` as shown in
  the table. The OpenAI and Anthropic SDKs follow this header over their
  status-based defaults, so they stop retrying a spent budget (`402`) or
  a missing price (`403 price_unavailable`). They also stop retrying the
  `503` configuration errors, because a retry cannot fix a missing key.
- **`retry-after`** (whole seconds, rounded up) and **`retry-after-ms`**
  are on every `429 rate_limited`. For a per-key RPM limit, the value is
  the time left in the limiter's current one-minute window. For the Mojo
  binary's process-wide limiter (`RATE_LIMIT_RPS`), it is 1 second.
- Retry only codes marked `yes`, with backoff. Honour `retry-after` when
  it is present.
- Do not retry `budget_exceeded` or `price_unavailable`. Change the key,
  the budget or the model first.

## Streaming errors

Validation runs before any SSE bytes are sent, so auth, budget, rate-limit,
configuration and pre-first-frame upstream failures return the JSON error
above with the right status, not an event stream.

When the upstream fails after the stream has started, the gateway keeps
the frames it already sent and ends the stream with the dialect's error
event. For Chat Completions that is:

```text
data: {"error": {"message": "upstream provider error", "type": "upstream_error", "param": null, "code": "upstream_error"}}

data: [DONE]
```

The HTTP status is already `200` at that point, so check for an `error`
frame before `[DONE]`. Responses streams use an `event: error` event with
the Responses error payload (no `[DONE]`). Anthropic streams use
`event: error` with the Anthropic error body. Gemini streams use a `data:`
frame with the Google error object.

A structured-output request (`response_format` `json_object` /
`json_schema`) whose streamed content fails JSON or schema validation ends
with the same `data: {"error": ...}` frame carrying
`code: "structured_output_failed"` before `[DONE]`. Non-streaming failures
use the `502 structured_output_failed` envelope and the
`x-og-structured-output: failed` header.

## Request ids

Every response carries the same id in three headers: `x-request-id`,
`request-id` (the header the Anthropic SDK reads) and `x-og-request-id`.
This covers success, errors, `/health`, `/metrics` and SSE streams. An
inbound `X-Request-Id` is echoed unchanged. Otherwise the server sets
`req-` plus a monotonic counter. Quote this id when you report a problem.

## Authentication order

Both servers check the API key before they read the body. A request with
no key, or a bad key, gets `401 invalid_api_key` whatever the body holds,
even an unknown model or invalid JSON. Provider API keys never appear in
responses.

## Changes from earlier releases

| Case | Before | Now |
|---|---|---|
| Every error | `{"message", "type"}` | Adds `code` and `param`, plus the `x-og-error-code` and `x-should-retry` headers. |
| Token budget spent, or `max_cost_usd` cap exceeded | `429 rate_limit_error` | `402 budget_exceeded`, type `insufficient_quota`, `x-should-retry: false` |
| Unknown model | `400 invalid_request_error` | `404 model_not_found` (type unchanged) |
| Empty body (FastAPI) | `missing or empty field: model` | `invalid_json`, `empty request body` (the Mojo message) |
| Invalid JSON (Mojo) | `500` from the panic handler | `400 invalid_json` |
| Unknown model or bad JSON with no key (Mojo) | `400` | `401 invalid_api_key`. Auth runs first. |
| Upstream failure mid-stream | Bare `data: [DONE]` | Error frame, then `data: [DONE]` |
| Request ids | `x-request-id` only | `x-request-id`, `request-id` and `x-og-request-id` |
