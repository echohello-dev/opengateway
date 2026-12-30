# Configuration

See [Self-host chat models](local-models.md) for `LOCAL_SERVERS`, model IDs and local fallback examples.

Configure the gateway with environment variables or a `.env` file. The default Mojo server listens on `127.0.0.1:8080` with one worker. It reads `HOST` and `PORT` from the process environment, not from `.env`. The container image sets `HOST=0.0.0.0`. The worker count is fixed in [main.mojo](../opengateway/mojo/main.mojo).

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `ROOT_KEY` | `sk-root-change-me` | Admin key with full access. **Replace before deploying.** |
| `OPENAI_API_KEY` | _(unset)_ | Upstream key for `gpt-*` and `openai/*`. |
| `ANTHROPIC_API_KEY` | _(unset)_ | Upstream key for `claude-*` and `anthropic/*`. |
| `HOSTED_PROVIDERS` | `{}` | JSON object with [hosted chat keys and endpoints](providers.md). |
| `ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1` | Versioned API root for [Anthropic Messages](providers/anthropic.md). |
| `ROUTES_JSON` | _(unset)_ | JSON array of `RouteRule` objects, see [Routing table](#routing-table). |
| `DATABASE_URL` | _(unset)_ | PostgreSQL connection URL for virtual key lookups and token usage recording. |
| `REDIS_URL` | _(unset)_ | Redis connection URL for per-key request and token limits (RPM and TPM). |
| `DEFAULT_TIMEOUT` | `60` | Upstream request timeout in seconds for every provider adapter, on both servers. |
| `HOST` | `0.0.0.0` (FastAPI), `127.0.0.1` (Mojo) | Bind address. Mojo takes an IP address, and the container image sets `0.0.0.0`. |
| `PORT` | `8080` | Bind port. |
| `WORKERS` | `1` | FastAPI only. Number of uvicorn workers. |
| `DEBUG` | `false` | FastAPI only. Reload on file changes. |
| `LOG_LEVEL` | `INFO` | Python log level for both servers. See [Log level](#log-level). |
| `REQUIRE_AUTH` | `true` | When `true`, a chat request with no bearer token is 401. When `false`, that request is an anonymous caller. A presented token is still checked. See [Optional authentication](#optional-authentication). |
| `ENABLE_METRICS` | `true` | FastAPI only. Expose `GET /metrics`. `false` returns 404 and records nothing. |

API keys follow [`sk-og-{token}`](../adr/001-api-key-format.md), the same prefix shape as OpenAI, branded to OpenGateway.

## Optional stores

Both servers accept the root key without either store. Without `DATABASE_URL`, the gateway skips
virtual key lookups. Without `REDIS_URL`, it skips per-key RPM and TPM checks.

Copying [`.env.example`](../.env.example) sets both URLs to local services. If you only
need the root key for local development, comment out both lines in your copy.

## Log level

`LOG_LEVEL` filters Python logs on both servers. structlog (the FastAPI app and the provider adapters) and the `opengateway` stdlib logger (the Mojo bridge) drop records below the level. The default is `INFO`.

Accepted values are `DEBUG`, `INFO`, `WARNING`, and `ERROR`, compared case-insensitively. Any other value is treated as `INFO`, and a warning is logged once. `uv run opengateway` passes the same level to uvicorn.

The Mojo server's flare `StructuredLogger` line, one JSON object per HTTP response, is not filtered. It is an access log, not a leveled application log.

## Chat completion log

Each `POST /v1/chat/completions` writes one JSON object on the `opengateway.request` logger at INFO. `LOG_LEVEL` filters it on both servers. The line is separate from the Mojo flare access log.

| Field | Meaning |
|---|---|
| `event` | Always `chat_completion`. |
| `key_id` | `root`, `anonymous`, or the virtual key id. Empty when auth failed. |
| `model` | The request `model`. Empty when that field is missing, or when auth fails before the body is read. |
| `status` | HTTP status for this attempt. |
| `latency_ms` | Milliseconds from the start of the attempt. |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | From `usage`. Zeros when there is no usage object. |
| `cost_usd` | USD from the matched `ROUTES_JSON` prices and the actual token counts. Null when the rule has no prices, or when there is no usage object. |
| `stream` | True for the streaming path. |

The bearer token and the message body are not logged. A stream logs when the pump finishes, including when the client disconnects. Tokens are whatever usage object the stream had already carried. Spend recording is unchanged: a disconnect before the stream finishes still writes nothing to the virtual key. A failure before SSE headers logs at that moment, with zero tokens.

Both servers check auth before reading the body, so a rejected token logs an empty `model` and `stream` false.

`GET /health` and `GET /metrics` do not write this line.

## Error responses

Both servers return a failed chat as one JSON object. The body is not a framework `detail` wrapper:

```json
{"error": {"message": "budget exceeded", "type": "rate_limit_error"}}
```

| Status | `type` | When |
|---|---|---|
| 400 | `invalid_request_error` | The body is not a JSON object, or `model` / `messages` is missing or empty. Also an unknown model. |
| 401 | `authentication_error` | The bearer token is missing or invalid. Auth is checked before the body. |
| 403 | `permission_error` | The model is outside the key's allow-list. |
| 429 | `rate_limit_error` | Token budget, USD cost cap, per-key RPM, or per-key TPM. |
| 502 | `upstream_error` | The provider call failed. `error.code` says why. |
| 503 | `configuration_error` | The route matched, but the provider cannot be called. Both servers: that provider has no API key, or the primary adapter module is not installed. |

A missing API key on a shipped primary adapter is 503 `configuration_error` on both servers, including when `stream` is true. The message is `no API key configured for provider <module>`. Streaming requests get that JSON body, not an SSE response. This stays distinct from an unknown model (400) and from an upstream failure (502 `upstream_error`).

A routed model whose primary adapter cannot be imported (`bedrock/*`, `amazon.*`, or a `ROUTES_JSON` provider that is not in the tree) is 503 `configuration_error` on both servers. The message is `provider adapter not installed: <module>`. Streaming requests get that JSON body, not an SSE response. This is separate from a missing API key on a shipped adapter.

### Upstream failure codes

A provider failure is 502 `upstream_error` with the message `upstream provider error` on both servers, streaming or not. The upstream's own message is not forwarded. When a fallback ran, `code` describes the last provider tried.

| `code` | Cause | Same request may succeed later |
|---|---|---|
| `upstream_auth_failed` | The provider rejected the gateway's credential (401 or 403). | No |
| `upstream_rejected` | Another 4xx from the provider, except 429. | No |
| `upstream_rate_limited` | The provider answered 429. | Yes |
| `upstream_timeout` | No reply within `DEFAULT_TIMEOUT`. | Yes |
| `upstream_unavailable` | A 5xx, a refused or dropped connection. | Yes |
| `upstream_invalid_response` | A reply the gateway could not read, or a stream that closed with no data. | Unknown |
| `upstream_error` | Any other provider failure. | Unknown |

A stream that fails after its first frame has already answered 200, so it ends with one error event and then `[DONE]`:

```text
data: {"error": {"message": "upstream provider error", "type": "upstream_error", "code": "upstream_unavailable"}}

data: [DONE]
```

These codes cover provider failures only. Other rows in the table above carry no `code` yet, and no retry headers are sent; [issue #127](https://github.com/echohello-dev/opengateway/issues/127) tracks the full taxonomy, so these names may change.

## Optional authentication

`REQUIRE_AUTH` defaults to `true` on both servers. A chat request whose `Authorization` header is missing or is not a bearer token is HTTP 401 `authentication_error` with the message `missing or malformed authorization header`. Both servers run that check before reading the body, so a rejected caller gets 401 whatever it sent and cannot tell which models are routed.

Set `REQUIRE_AUTH=false` to accept a missing or malformed header as an anonymous caller. The caller has no model allow-list, no token budget, no USD cost cap, and no RPM limit. Token usage is not written to a virtual key. `opengateway_tokens_total` still counts a successful completion.

A bearer token that is present is checked either way. The root key and a stored virtual key keep their limits. An unknown key stays 401 `authentication_error`. Unary and streaming chat use this check. `GET /health` and `GET /metrics` do not require a key.

## Routing table (`ROUTES_JSON`)

Pin a model to a primary provider with optional fallback, plus pricing for the cost cap:

```bash
ROUTES_JSON='[
  {
    "model": "gpt-4o-mini",
    "primary": "openai",
    "input_price_per_1k": 0.00015,
    "output_price_per_1k": 0.0006,
    "max_output_tokens": 16384
  },
  {
    "model": "gpt-4o",
    "primary": "openai",
    "fallback": "anthropic",
    "input_price_per_1k": 0.0025,
    "output_price_per_1k": 0.01,
    "max_output_tokens": 4096
  }
]'
```

- `model`: exact match against the request body.
- `primary` / `fallback`: short provider name (`openai`, `anthropic`) or full module path (`opengateway.providers.openai`).
- Pricing fields are USD per 1k tokens. They drive the per-key `max_cost_usd` cap (below); if unset, the cap is not enforced.
- `max_output_tokens`: output limit assumed when the request sends neither `max_tokens` nor `max_completion_tokens`. The Anthropic adapter also sends it upstream; other adapters do not.

When `ROUTES_JSON` is unset, or the request model matches no rule, the bridge falls through to the legacy prefix-based routing (`gpt-*` to OpenAI, `claude-*` to Anthropic, `bedrock/*` to Bedrock). The [Anthropic adapter](providers/anthropic.md) translates the request to native Messages at `{base}/messages`. A rule does not need one of those prefixes: `model` is an exact match. The Mojo handler calls `resolve_provider_module` on the bridge after auth, and the FastAPI router calls `resolve_route`, so a name such as `local-writer` is served on both servers when a rule names it. Drift between the Python prefix table and the Mojo prefix mirror is guarded by `tests/test_mojo_bridge.py::test_routing_rules_match_mojo_router`.

## Per-key USD cost cap

Set `max_cost_usd` on a virtual key (column added to the `virtual_keys` table). The bridge estimates the upstream cost of each request before calling the provider:

```
estimate = prompt_chars / 4 × input_price + output_limit × output_price
```

When `budget_used + estimate > max_cost_usd`, the request is rejected with `429 rate_limit_error` before any upstream call. Over-estimation is the right bias for a cap. The cap is independent from the token-denominated `max_budget` field (ADR-003 §166), so set both, set either, or set neither. The FastAPI dev server uses the same per-request estimate as the Mojo bridge and returns 429 before it resolves a provider, including when `stream` is true.

## Token spend recording

After a successful chat completion, both servers add `usage.total_tokens` to that virtual key's `budget_used`. A stream counts the latest usage object in the forwarded chunks. The bridge asks the upstream for one by setting `stream_options.include_usage`. Nothing is recorded when that object is missing, the total is zero, the caller is the root key, or the client disconnects before the stream finishes. A failure to write the total is logged and does not change the HTTP response. The FastAPI dev server calls the same helper as the Mojo bridge, including when `stream` is true.

## Per-key request rate

`rpm_limit` on a virtual key is a requests-per-minute cap. The bridge checks it after the token budget and the USD cost cap, and before any provider call. A denial is HTTP 429 and the message includes `rate limit`. The check is a no-op when the key has no `rpm_limit`, or when `REDIS_URL` is unset. If Redis errors, the limiter fails open and admits the request. The FastAPI dev server calls the same helper, including when `stream` is true, so a limited key is 429 rather than 503 when the upstream key is unset. The root key has no `rpm_limit`.

## Per-key token rate

`tpm_limit` on a virtual key is a tokens-per-minute cap. The bridge checks it after the per-key RPM limit and before any provider call. A denial is HTTP 429 and the message includes `rate limit` and `tpm`. The check is a no-op when the key has no `tpm_limit`, or when `REDIS_URL` is unset. If Redis errors, the limiter fails open and admits the request.

The reservation is an upper bound, the same bias as the cost cap. Prompt tokens are the JSON length of `messages` divided by 4, and at least 1. Completion tokens are the larger of the request's `max_tokens` and `max_completion_tokens`, otherwise the route's `max_output_tokens`, otherwise 4096. The cost cap counts them the same way. An admission adds that estimate to a weighted sliding window. A denial adds nothing. Actual `usage` is not added on top, so the window can sit above the real spend. The buckets are separate from the RPM buckets. The FastAPI dev server calls the same helper, including when `stream` is true, so a limited key is 429 rather than 503 when the upstream key is unset. The root key has no `tpm_limit`.

## Provider fallback

When the primary provider returns a retryable failure (`5xx`, `429`, connection / timeout), the bridge retries the request against `fallback` once. A stream that closes with no data is retried the same way. Non-retryable failures (4xx other than 429) surface immediately: the request is broken, not the provider.

That single fallback attempt is the only retry. The primary provider is not retried or backed off, and a route without a `fallback` returns the failure straight away.

Streaming falls back only before the first frame is queued. Both servers wait for that frame before answering, so a stream that never starts is a JSON error, not a 200. The wait is capped at twice `DEFAULT_TIMEOUT` plus 5 seconds across both providers, keep-alive comments included; at the cap the upstream read is cancelled and the client gets `upstream_timeout`. Mid-stream errors are never retried: the client gets an error event and `[DONE]` (see [upstream failure codes](#upstream-failure-codes)).

## Request id

Both servers set `X-Request-Id` on every HTTP response, including `/health`, `/metrics`, JSON errors, and SSE streams. An inbound `X-Request-Id` is echoed unchanged. When the header is missing or empty, the server generates `req-` plus a monotonic counter (`time.perf_counter_ns` on FastAPI, flare's `perf_counter_ns` on Mojo). The value is a response header only. It is not added to the error envelope.

## Prometheus metrics (FastAPI)

`GET /metrics` returns a Prometheus text exposition. The route is unauthenticated, matching the Mojo server. `ENABLE_METRICS=false` disables both the route (404) and recording.

The scrape is process-local and uses a private registry, so it does not include the default process collector. `GET /metrics` is not counted. A path that matches no route is labelled `unmatched`. Latency buckets run from 5 milliseconds to 60 seconds.

| Series | Type | Labels |
|---|---|---|
| `opengateway_http_requests_total` | counter | `method`, `path`, `status` |
| `opengateway_http_request_duration_seconds` | histogram | `method`, `path` |
| `opengateway_http_requests_in_flight` | gauge | |
| `opengateway_http_errors_total` | counter | `method`, `path` |
| `opengateway_tokens_total` | counter | `model` |

`opengateway_http_errors_total` counts responses whose status is 500 or higher, including a handler that raises before a response starts.

`opengateway_tokens_total` counts `usage.total_tokens` from a successful FastAPI chat completion, labelled by the request `model`. A missing or zero total adds nothing. A stream the client closes before it finishes adds nothing. Failed requests add nothing. `ENABLE_METRICS=false` leaves the counter at zero.

The Mojo binary also serves `GET /metrics`, with flare's series (`flare_http_requests_total`, `flare_http_request_duration_seconds`, plus the in-flight gauge and error counter). Those HTTP names are not the same series. The scrape appends `opengateway_tokens_total`, the same series name as FastAPI, counted by the Mojo bridge from `usage.total_tokens` on a successful chat completion and labelled by the request `model`. A missing or zero total adds nothing. A stream the client cancels before it finishes adds nothing. A request that fails before a completion is returned adds nothing. A stream that already carried a usage object and then fails mid-flight still counts that total, matching the FastAPI server. `ENABLE_METRICS` does not apply here: the route stays on and the counter keeps recording. Worker threads share one process-wide counter.

## TLS termination (in-binary)

Set `TLS_CERT_FILE` and `TLS_KEY_FILE` (PEM-encoded) to terminate TLS inside the Mojo binary via flare's reactor-side TLS state machine, no sidecar and no edge LB. Mojo serves HTTPS when both paths are set and plain HTTP otherwise. Both use the `HOST` and `PORT` above. `TLS_PORT` is not read.

```bash
$ TLS_CERT_FILE=./server.pem TLS_KEY_FILE=./server.key ./og-tls3
opengateway (mojo): HTTPS on 127.0.0.1:8080 with 1 workers

$ curl --cacert ./server.pem --resolve localhost:8080:127.0.0.1 \
    https://localhost:8080/health
{"status":"ok"}
```

> **Self-signed cert gotcha.** The in-binary TLS path requires the cert subject to match the hostname curl uses. Generate the cert with `CN=localhost` (not `CN=127.0.0.1`) and use `--resolve localhost:8080:127.0.0.1` so the cert verifies. Hitting `https://127.0.0.1:8080/health` directly will exit code 60 silently under `curl -s` and look like a hang.

## Demo without an API key (mock upstream)

No OpenAI key? The repo ships a mock SSE upstream so the full path (gateway to provider to streaming client) runs offline:

```bash
$ python tests/mock_upstream.py 9100 &
mock upstream on 127.0.0.1:9100
```

Then set these in `.env` instead of a real key:

```bash
OPENAI_API_KEY=sk-mock-local
OPENAI_BASE_URL=http://127.0.0.1:9100/v1
```

Restart the gateway and hit `/v1/chat/completions` as in the README. The mock replies `"Hello, streaming world!"`, or four SSE frames when `"stream": true`. Works with both servers.
