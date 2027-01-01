# Configuration

See [Self-host chat models](local-models.md) for `LOCAL_SERVERS`, model IDs and local fallback examples.

Configure the gateway with environment variables or a `.env` file. The default Mojo server listens on `127.0.0.1:8080` with one worker. It reads `HOST` and `PORT` from the process environment, not from `.env`. The container image sets `HOST=0.0.0.0`. The worker count is fixed in [main.mojo](../opengateway/mojo/main.mojo).

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `ROOT_KEY` | _(required)_ | Admin key with full access. Startup fails if unset, set to the historical `sk-root-change-me` default, shorter than 12 characters, or trivially repetitive. Generate with `openssl rand -hex 32`. |
| `OPENAI_API_KEY` | _(unset)_ | Upstream key for `gpt-*` and `openai/*`. |
| `ANTHROPIC_API_KEY` | _(unset)_ | Upstream key for `claude-*` and `anthropic/*`. |
| `HOSTED_PROVIDERS` | `{}` | JSON object with [hosted chat keys and endpoints](providers.md). |
| `ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1` | Versioned API root for [Anthropic Messages](providers/anthropic.md). |
| `ROUTES_JSON` | _(unset)_ | Legacy JSON array of `RouteRule` objects, see [Routing table](#routing-table). Bootstrapped into the model catalogue with canonical `<provider>/<model>` IDs and legacy aliases. |
| `MODELS_JSON` (`CATALOGUE_JSON`) | _(unset)_ | Model catalogue definitions: per-dialect routes, ordered providers, flags, pricing, aliases and custom models. See [docs/models.md](models.md). |
| `PROVIDERS_JSON` | _(unset)_ | Provider metadata overrides: enabled state, module, key requirement, first-party flag and retirement date. See [docs/models.md](models.md). |
| `STRATEGIES_JSON` | _(unset)_ | Declarative routing strategy definitions, including `strategy-tree.v1` pipelines. See [docs/routing.md](routing.md). |
| `ROUTERS_JSON` | _(unset)_ | Synthetic router model IDs with members and a strategy; built-in `og/` routers can be hidden or disabled here. See [docs/routing.md](routing.md). |
| `BENCHMARKS_JSON` | _(unset)_ | Benchmark facts (`intelligence`, `time_per_task`, optional `cost_per_task`), provider/dialect/reasoning-effort variants, metric versions and source metadata. See [docs/routing.md](routing.md). |
| `MAX_NATIVE_ATTEMPTS` | `8` | Maximum native provider attempts per request, `1`–`16`. `1` disables fallback; per-request override is `x-og-max-attempts`. |
| `ROUTING_COST_CONSTRAINT` | `0.01` | Per-task cost ceiling used by built-in `og/` cost-constrained routers. |
| `WORKSPACE_PAUSED` | `false` | Global pause of model availability (`workspace_paused` state). Per-workspace pause/archive is managed through the control-plane API; see [docs/control-plane.md](control-plane.md). |
| `DATABASE_URL` | _(unset)_ | PostgreSQL connection URL for virtual key lookups, usage recording, traces and control-plane state. |
| `CONTROL_PLANE_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise embedded SQLite. Override with `sqlite` or `postgres`. |
| `CONTROL_PLANE_DB_PATH` | `.opengateway/control-plane.sqlite3` | Embedded SQLite control-plane state path (dev/tests). |
| `REDIS_URL` | _(unset)_ | Redis connection URL for per-key request and token limits (RPM and TPM). |
| `DEFAULT_TIMEOUT` | `60` | Upstream request timeout in seconds for every provider adapter, on both servers. |
| `RATE_LIMIT_FAILURE_MODE` | `fail-open` | Redis limiter outage policy for configured RPM/TPM limits: `fail-open` admits with a warning, `fail-closed` rejects with 429. |
| `RETRY_BACKOFF_BASE_SECONDS` | `0.25` | Base delay for bounded same-target retries (exponential backoff). |
| `RETRY_BACKOFF_MAX_SECONDS` | `8` | Maximum backoff delay; jitter is applied within this cap. |
| `RETRY_JITTER_FRACTION` | `0.25` | ± jitter fraction applied to backoff delays. |
| `RETRY_TIME_BUDGET_SECONDS` | `30` | Per-request retry wait budget; upstream `Retry-After` hints longer than the remaining budget skip the retry. |
| `RETRY_SAME_TARGET_ATTEMPTS` | `1` | Same-target retries for the final remaining provider target (continuations use up to 3). Provider fallback is never amplified by duplicate primary retries. |
| `HEALTH_ENABLED` | `true` | Enable the process-wide provider/deployment circuit breaker and cooldown. |
| `HEALTH_FAILURE_RATE_THRESHOLD` | `0.5` | Failure-rate threshold that opens a provider breaker once `HEALTH_MIN_REQUESTS` samples are present. |
| `HEALTH_MIN_REQUESTS` | `5` | Minimum samples in the health window before the failure-rate threshold applies. |
| `HEALTH_WINDOW_SECONDS` | `60` | Sliding window for provider health samples. |
| `HEALTH_CONSECUTIVE_FAILURE_THRESHOLD` | `5` | Consecutive deployment failures that open the breaker regardless of rate volume. |
| `HEALTH_COOLDOWN_SECONDS` | `30` | Initial open cooldown; failures on half-open probes escalate exponentially up to the max. |
| `HEALTH_MAX_COOLDOWN_SECONDS` | `300` | Cap for escalated provider cooldowns. |
| `HOST` | `127.0.0.1` (Mojo) / `0.0.0.0` (FastAPI) | Bind address. The Mojo binary/container default is loopback-only; the container image sets `HOST=0.0.0.0` and the Helm chart sets `gateway.host=0.0.0.0` inside the pod. |
| `PORT` | `8080` | Bind port (both servers). |
| `WORKERS` | `1` | Worker count (Mojo reactor workers; uvicorn workers on FastAPI). |
| `DEBUG` | `false` | Reload on file changes. |
| `LOG_LEVEL` | `INFO` | Python log level for both servers. See [Log level](#log-level). |
| `REQUIRE_AUTH` | `true` | When `true`, a chat request with no bearer token is 401. When `false`, a Chat Completions request without one is an anonymous caller; dialect and management endpoints still require a token. A presented token is still checked. See [Optional authentication](#optional-authentication). |
| `OG_ALLOW_INSECURE_DEV_DEFAULTS` | `false` | Local-development escape hatch that permits the default/weak `ROOT_KEY` at startup. Never enable on a reachable deployment. |
| `ENABLE_METRICS` | `true` | FastAPI only. Expose `GET /metrics`. `false` returns 404 and records nothing. |
| `CREDENTIAL_STORE_PATH` | `provider-credentials.json` | Encrypted provider credential store file. |
| `CREDENTIAL_KEK_FILE` | _(unset)_ | File KEK path for credential encryption. Mutually exclusive with KMS. |
| `CREDENTIAL_KMS_KEY_ID` | _(unset)_ | Optional AWS KMS key id/ARN for credential encryption (requires `boto3`, shipped in the runtime image). |
| `CREDENTIAL_KMS_REGION` | _(unset)_ | AWS region for the KMS client (falls back to `AWS_REGION`). |
| `PROVIDER_KEY_POOLS_FILE` | _(unset)_ | YAML/JSON provider key-pool config file. |
| `PROVIDER_KEY_POOLS_JSON` | _(unset)_ | Inline JSON provider key-pool config. |
| `WORKLOAD_IDENTITIES_JSON` | _(unset)_ | JSON array of workload identity principals. |
| `SSO_ENABLED` | `true` | Enable OIDC SSO when an issuer and client id are configured. |
| `SSO_PRESET` | `generic` | OIDC provider preset: `generic`, `entra` or `okta`. |
| `SSO_ISSUER` / `SSO_CLIENT_ID` / `SSO_CLIENT_SECRET` | _(unset)_ | OIDC provider issuer, client id and client secret. `OIDC_*` aliases accepted. |
| `SSO_REDIRECT_URI` | derived from request | Registered callback URI (normally `https://<gateway>/admin/v1/sso/callback`). |
| `SSO_SCOPES` | `openid profile email` | OIDC scopes. |
| `SSO_GROUPS_CLAIM` | `groups` | Claim carrying IdP group names. |
| `SSO_GROUP_ROLE_MAP_JSON` | `{}` | JSON object mapping IdP groups to org/workspace roles. |
| `SSO_ALLOWED_EMAIL_DOMAINS` | _(unset)_ | Optional comma-separated or JSON list of allowed email domains. |
| `SSO_DEFAULT_ORG_ROLE` | `member` | Org role when no mapped org group matches; empty disables the default. |
| `SSO_REQUIRE_SSO` | `false` | Disable local dashboard session creation; OIDC SSO and break-glass recovery remain. |
| `SSO_ACCOUNT_LINKING` | `verified_email` | `verified_email` links existing users by verified email; `disabled` refuses implicit linking. |
| `SSO_AUTO_PROVISION` | `true` | Create users on first SSO login. |
| `SSO_SESSION_TTL_HOURS` | `12` | SSO dashboard session lifetime (1–720 hours). |
| `SSO_POST_LOGIN_REDIRECT` | _(unset)_ | Optional frontend redirect after SSO callback (`#session_token=...`). |
| `SSO_AUTHORIZATION_ENDPOINT` / `SSO_TOKEN_ENDPOINT` / `SSO_JWKS_URI` / `SSO_USERINFO_ENDPOINT` | from discovery | Optional OIDC endpoint overrides. |
| `SSO_HTTP_TIMEOUT` | `10` | OIDC HTTP timeout in seconds. |
| `SSO_STATE_TTL_SECONDS` | `600` | SSO authorization state lifetime. |
| `SCIM_ENABLED` | `true` | Enable SCIM 2.0 provisioning endpoints under `/scim/v2`. |
| `SCIM_TOKEN_PREFIX` | `scim_` | Prefix for SCIM bearer tokens. |
| `TRACE_ENABLED` | _(unset, enabled)_ | Request trace recording. Set `true`/`false` to pin; when unset metadata recording defaults on and the admin runtime toggle is allowed. |
| `TRACE_CAPTURE_TEXT` | `false` | Allow prompt/response/tool text capture when a request also sends `x-og-trace-text: true`. |
| `TRACE_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise embedded SQLite. Override with `sqlite` or `postgres`. |
| `TRACE_DB_PATH` | `.opengateway/traces.sqlite3` | Embedded SQLite trace database path. |
| `TRACE_RETENTION_DAYS` | `30` | Trace retention max age. |
| `TRACE_RETENTION_BYTES` | `536870912` | Trace retention max total payload bytes (512 MiB). |
| `TRACE_RETENTION_MAX_COUNT` | _(unset)_ | Optional trace retention max record count. |
| `TRACE_SWEEP_INTERVAL_SECONDS` | `0` | Write-triggered retention sweep throttle (`0` = every write). |
| `RETENTION_SWEEP_INTERVAL_SECONDS` | `60` | Background trace/audit retention sweep timer (`0` disables timer; startup sweep still runs). |
| `TRACE_RECORDING_REFRESH_SECONDS` | `1` | Refresh interval for replicas reading the shared runtime recording toggle. |
| `PUBLIC_URL` | _(unset)_ | Public gateway origin used for device verification links and derived SSO callback URI. |
| `BUDGET_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise embedded SQLite. Override with `sqlite` or `postgres`. |
| `BUDGET_DB_PATH` | `.opengateway/budgets.sqlite3` | Embedded SQLite budget/spend/alert database path. |
| `BUDGET_RESERVATION_TTL_SECONDS` | `900` | TTL for crash-orphaned pre-dispatch budget reservations. |
| `BUDGET_SPOOL_PATH` | `.opengateway/spend-spool.jsonl` | Durable local spool for spend settlements during ledger outages. |
| `MAX_REQUEST_OUTPUT_TOKENS` | `65536` | Maximum requested output tokens per request (`0` disables the cap). |
| `BUDGET_KEY_CONCURRENCY` | `32` | Concurrent request cap per key while a budget applies. |
| `BUDGET_SCOPE_CONCURRENCY` | `256` | Concurrent request cap per other applicable budget scope. |
| `ALERT_THRESHOLDS` | `50,80,100` | Default spend threshold percentages for budgets without explicit thresholds. |
| `ALERT_EVAL_INTERVAL_SECONDS` | `15` | Periodic alert evaluation and retry tick interval (`0` disables). |
| `ALERT_RETENTION_DAYS` | `180` | Alerts older than this are deleted. |
| `ALERT_READ_AFTER_DAYS` | `30` | Alerts older than this are treated as read. |
| `ALERT_DELIVERY_MAX_ATTEMPTS` | `10` | Maximum delivery attempts per alert recipient. |
| `ALERT_DELIVERY_WINDOW_HOURS` | `24` | Delivery retry window. |
| `ALERT_DELIVERY_BACKOFF_SECONDS` | `1` | Exponential backoff base (capped at 3600s). |
| `ALERT_MAX_CONNECTIONS` | `4` | Cap on concurrent alert delivery connections. |
| `ALERT_TEST_SEND_COOLDOWN_SECONDS` | `30` | Per-actor/channel test-send rate limit. |
| `SMTP_HOST` | _(unset)_ | SMTP host for alert email delivery. |
| `SMTP_PORT` | `587` | SMTP port. |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | _(unset)_ | Optional SMTP auth (password never returned). |
| `SMTP_USE_TLS` | `true` | Require a successful STARTTLS upgrade before login or send; a TLS failure aborts delivery (no plaintext downgrade). |
| `SMTP_SSL` | `false` | Use implicit TLS (`SMTP_SSL`) instead of STARTTLS (for example port 465). |
| `SMTP_FROM` | `opengateway@localhost` | Alert email sender. |
| `ALERT_EMAIL_TO` | _(unset)_ | Comma-separated default alert email recipients. |
| `SLACK_WEBHOOK_URL` | _(unset)_ | Default Slack incoming webhook (never returned by API). |
| `SLACK_BOT_TOKEN` / `SLACK_CHANNEL` | _(unset)_ | Optional Slack app token and channel. |
| `ALERT_WEBHOOK_ALLOWED_HOSTS` | _(empty)_ | Extra hostnames allowed for alert webhook delivery in addition to `hooks.slack.com`. HTTPS only. |
| `ALERT_ALLOW_PRIVATE_WEBHOOKS` | `false` | Explicit local/test override permitting private/loopback webhook targets such as Mailpit/HTTP stubs. Never enable on a reachable deployment. |
| `RESPONSE_STORE_TTL_SECONDS` | `86400` | TTL for OpenAI Responses state used by `previous_response_id`. |
| `RESPONSE_STORE_PATH` | `.opengateway/responses.sqlite3` | Embedded SQLite response store when Redis/Postgres are unset. |
| `RESPONSE_STORE` | `auto` | Responses store backend override: `auto`, `redis`, `postgres` or `sqlite`. |
| `RESPONSE_STORE_PURGE_INTERVAL_SECONDS` | `60` | Minimum interval between expired-response purges (also purged on save and by the FastAPI lifespan task). |
| `GEMINI_FILES_MAX_FILE_BYTES` | `20971520` | Gemini Files per-file upload limit in bytes. |
| `GEMINI_FILES_MAX_BYTES` | `104857600` | Gemini Files total stored bytes per key. |
| `GEMINI_FILES_MAX_COUNT` | `100` | Gemini Files maximum stored files per key. |
| `TRACE_INGEST_TOKEN` | _(unset)_ | Write-only token for `POST /observability/v1/traces`; rejected on read routes. Aliases: `OBSERVABILITY_INGEST_TOKEN`, `OTEL_INGEST_TOKEN`. |
| `TRACE_INGEST_WORKSPACE_ID` | _(unset)_ | Pin all OTLP-ingested spans to this workspace; client `gateway.workspace` attributes are ignored. |
| `MAX_JSON_BODY_BYTES` | `10485760` | Maximum raw request body size in bytes (10 MiB) for FastAPI, Mojo bridge, dialect, control-plane, dashboard and OTLP ingest endpoints. Alias: `MAX_REQUEST_BODY_BYTES`. |
| `MAX_JSON_DEPTH` | `64` | Maximum JSON nesting depth for request bodies. |
| `MAX_DECOMPRESSED_BODY_BYTES` | `33554432` | Maximum decoded body size after gzip/deflate/brotli decompression (32 MiB). Alias: `MAX_JSON_DECOMPRESSED_BYTES`. |
| `MAX_COMPRESSION_RATIO` | `100` | Maximum decoded/raw expansion ratio for compressed request bodies above the 1 KiB evaluation floor; prevents zip bombs. Alias: `MAX_DECOMPRESS_RATIO`. |
| `MAX_CONTENT_ENCODING_LAYERS` | `1` | Maximum stacked `Content-Encoding` values accepted (1–4); multiple layers fail closed. |
| `JSON_CONTENT_TYPES` | `application/json` | Allowlist of media types for JSON request bodies; `application/*+json` is always accepted for `application/json`. Missing/wrong content type is `400 invalid_request`. |
| `GUARDRAILS_JSON` | _(empty)_ | JSON array of deterministic guardrail rules; see [guardrails.md](guardrails.md). Invalid rules fail startup. |
| `GUARDRAIL_EXECUTION` | `sequential` | `sequential` or `parallel` guardrail evaluation (parallel is used only when no matched rule uses `modify`). |
| `OUTBOUND_ALLOWED_HOSTS` | _(empty)_ | Additional hostnames explicitly allowed by the central outbound policy for operator-configured destinations. Host allowlisting does not bypass private-address resolution checks. |
| `OUTBOUND_ALLOW_PRIVATE_NETWORKS` | `false` | Explicit local/test override permitting loopback/private/link-local outbound targets for OIDC, OTLP, provider base URLs and alert webhooks. Never enable on a reachable production deployment; alert-specific `ALERT_ALLOW_PRIVATE_WEBHOOKS` remains supported. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | _(unset)_ | OTLP/HTTP collector base URL; `/v1/traces` appended unless present. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | _(unset)_ | Explicit OTLP/HTTP traces URL; wins over the base endpoint. |
| `OTEL_EXPORTER_OTLP_HEADERS` / `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | _(unset)_ | URL-encoded `key=value` headers for the collector. |
| `OTEL_SERVICE_NAME` | `opengateway` | OTLP `service.name` resource attribute. |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | `10000` (ms) | OTLP export timeout, capped at 10 seconds. Seconds overrides: `OTEL_EXPORTER_OTLP_TIMEOUT_SECONDS`, `OTEL_EXPORT_TIMEOUT_SECONDS`. |
| `OTEL_MAX_INFLIGHT` | `64` | Maximum concurrent OTLP destination exports (capped at 64); excess spans are dropped. |
| `OTEL_SDK_DISABLED` | `false` | Disable all OTLP export. |
| `OTEL_DRAINS` | _(all resolvable)_ | Optional comma-separated named-drain allow-list (`braintrust`, `arize`, `signoz`, `langsmith`, `langfuse`, `weave`, `galileo`, `datadog`, `honeycomb`, `new-relic`). Each drain reads its vendor env keys and is skipped when required vars are missing; see [docs/observability.md](observability.md). |
| `AUDIT_ENABLED` | `true` | Enable the control-plane audit log. |
| `AUDIT_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise SQLite. |
| `AUDIT_DB_PATH` | `.opengateway/audit.sqlite3` | Embedded SQLite audit log path. |
| `AUDIT_RETENTION_DAYS` | `365` | Audit event max age. |
| `AUDIT_RETENTION_MAX_EVENTS` | `100000` | Audit event max count (aliases `AUDIT_MAX_EVENTS`, `AUDIT_RETENTION_EVENTS`). |
| `AUDIT_RETENTION_MAX_COUNT` | _(unset)_ | Optional second audit count cap. |
| `AUDIT_SWEEP_INTERVAL_SECONDS` | `0` | Automatic audit retention sweep interval (`0` = every write). |

Multi-scope budgets, UTC windows, `/v1/limits`, budget headers, alert inbox, delivery channels and overrun guidance are documented in [docs/budgets.md](budgets.md) and [docs/alerts.md](alerts.md).

API keys follow [`sk-og-{token}`](../adr/001-api-key-format.md), the same prefix shape as OpenAI, branded to OpenGateway.

Encrypted provider credentials, companion settings, key pools, workload identity principals, management endpoints, backup guidance and rotation flow are documented in [docs/provider-credentials.md](provider-credentials.md). The control-plane workspaces, roles, API key lifecycle, admin-key presets, authz boundaries and review-before-apply workflow are documented in [docs/control-plane.md](control-plane.md). Dashboard OIDC SSO (including Entra ID and Okta setup, account linking, require-SSO and recovery) is documented in [docs/sso.md](sso.md); SCIM 2.0 token management, Users/Groups provisioning, disable holds, conflict codes and group default budgets are documented in [docs/scim.md](scim.md).

## Request and outbound safeguards

JSON routes accept `application/json` and `application/*+json` only (empty
bodies still report `invalid_json`). Gzip/x-gzip, deflate and brotli request
bodies are decoded with bounded streaming decompression: raw size, decoded
size, encoding-layer count and expansion ratio are capped, and unknown,
multiple-layer, malformed or truncated encodings fail closed. The same shared
validation runs on FastAPI routes, dialect handlers, the control-plane/SCIM
JSON routes, OTLP ingest and the Mojo bridge (which receives the
`Content-Type`/`Content-Encoding` headers from the Mojo handler).

Operator-configured outbound URLs (alert webhooks, OIDC discovery/token/JWKS/
userinfo, OTLP collector and named drains, provider/custom-model base URLs)
pass through the central outbound policy in `opengateway/outbound.py`: only
HTTP(S) without embedded credentials, DNS resolved and checked against
private/loopback/link-local/metadata addresses, with public targets pinned to
the validated IP and Host header. Local tests and private collectors/IdPs must
set `OUTBOUND_ALLOW_PRIVATE_NETWORKS=1` (or the alert-specific
`ALERT_ALLOW_PRIVATE_WEBHOOKS=1` + `ALERT_WEBHOOK_ALLOWED_HOSTS`).

This includes a private `OPENAI_BASE_URL` or `ANTHROPIC_BASE_URL`, such as a
mock or a proxy on loopback. [`LOCAL_SERVERS`](local-models.md) entries are the
exception: they are meant to be private and do not need the opt-in.

## Response usage headers

Non-streaming successful responses include:

| Header | Example | Meaning |
|---|---|---|
| `x-og-tokens-prompt` | `12` | Prompt/input tokens reported by the provider |
| `x-og-tokens-completion` | `34` | Completion/output tokens reported by the provider |
| `x-og-tokens-total` | `46` | Total tokens |
| `x-og-cost-usd` | `0.00123400` | Route-priced cost from catalogue pricing (0 when unpriced/route has no price) |

Streaming responses send headers before terminal usage is known, so usage is
settled at stream end and is not available as response headers.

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

The bearer token and the message body are not logged. A stream logs when the pump finishes, including when the client disconnects. Tokens are whatever usage object the stream had already carried. A disconnect still records spend: the usage the provider had reported, otherwise an estimate from the prompt and the text already streamed. A failure before SSE headers logs at that moment, with zero tokens.

Both servers check auth before reading the body, so a rejected token logs an empty `model` and `stream` false.

`GET /health` and `GET /metrics` do not write this line.

## Error responses

Every failure has one JSON object with a stable `error.code`. The body is never a framework `detail` wrapper:

```json
{"error": {"message": "budget exceeded", "type": "insufficient_quota", "param": null, "code": "budget_exceeded"}}
```

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_json`, `invalid_request` | The body is not a JSON object, or `model` / `messages` is missing or empty. |
| 401 | `invalid_api_key` | The bearer token is missing or invalid. Auth is checked before the body. |
| 402 | `budget_exceeded` | Token/key budget spent, or a multi-scope budget/precheck would be exceeded. Carries `x-should-retry: false` and `error.limit`. |
| 403 | `permission_denied` | The model is outside the key's allow-list. |
| 403 | `price_unavailable` | A refusing budget applies to a model with no known price (`x-should-retry: false`). |
| 404 | `model_not_found` | No route or provider serves the model. |
| 429 | `rate_limited` | Per-key RPM, per-key TPM or budget concurrency cap. Carries `retry-after` and `retry-after-ms`; concurrency refusals carry scope metadata. |
| 422 | `unsupported` | Strict fidelity refused a field the route cannot honour, or a non-degradable field (streaming/images/files/context) was unsupported. `error.param` names the field. |
| 502 | `upstream_error`, `upstream_*` | The provider call failed. `error.code` says why; see [upstream failure codes](#upstream-failure-codes). |
| 502 | `structured_output_failed` | A requested `response_format` was not valid JSON or failed schema enforcement. Carries `x-og-structured-output: failed`. |
| 503 | `provider_not_configured`, `provider_adapter_missing` | The route matched, but the provider cannot be called: it has no API key, or its adapter module is not installed. |

The full code table, the retry headers, the streaming error event and the list of behaviour changes are in [docs/errors.md](errors.md).

A missing API key on a shipped adapter (`openai`, `anthropic`) is 503 `provider_not_configured` on both servers, including when `stream` is true. The message is `no API key configured for provider <module>`. Streaming requests get that JSON body, not an SSE response.

A routed model whose primary adapter cannot be imported (`bedrock/*`, `amazon.*`, or a `ROUTES_JSON` provider that is not in the tree) is 503 `provider_adapter_missing` on both servers. The message is `provider adapter not installed: <module>`. Streaming requests get that JSON body, not an SSE response.

## Model catalogue, IDs and discovery

Canonical model IDs are `<provider>/<model>` (for example
`openai/gpt-4o-mini`), responses echo the caller's model ID, and legacy
`ROUTES_JSON`/prefix names remain accepted. `GET /v1/models` lists models
the calling key can call with dialect, provider order and pricing
metadata; single-model lookup is `GET /v1/models/{model}`. Request headers
`x-og-provider` (allow-list) and `x-og-provider-order` (preference order)
narrow or reorder providers per request. See
[docs/models.md](models.md) for the `MODELS_JSON`/`PROVIDERS_JSON` schema,
ordering rules, availability states, custom model flow and examples.

## Multi-dialect endpoints

Besides `POST /v1/chat/completions`, the gateway serves the OpenAI Responses
dialect (`POST /v1/responses`), native Anthropic Messages
(`POST /v1/messages`, `/v1/messages/count_tokens`) and Gemini GenerateContent
(`/v1/models/{model}:generateContent`, `:streamGenerateContent?alt=sse`,
`:countTokens`) plus limited Gemini Files endpoints. Auth headers, supported
fields, streaming event lifecycles, stored response TTL and file limits are
documented in [docs/dialects.md](dialects.md).

## Fidelity (`x-og-fidelity`)

Requests may choose `x-og-fidelity: strict` or `best_effort` (default).
`strict` refuses fields the selected route cannot honour with
`422 unsupported` before dispatch; `best_effort` drops/approximates safely
degradable fields and returns a JSON `x-og-degradation` response header.
An invalid header value is `400 invalid_request`. See
[docs/fidelity.md](fidelity.md) for the capability table, field mappings,
degradation-report schema and structured-output failure signal.

Route capability overrides can be set per `ROUTES_JSON` entry:

```json
{
  "model": "local-writer",
  "primary": "my.provider",
  "capabilities": {"tools": false, "structured_output": false, "max_output_tokens": 2048}
}
```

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

When `budget_used + estimate > max_cost_usd`, the request is rejected with `402 budget_exceeded` (`x-should-retry: false`) before any upstream call. Over-estimation is the right bias for a cap. The cap is independent from the token-denominated `max_budget` field (ADR-003 §166), so set both, set either, or set neither. The FastAPI dev server uses the same per-request estimate as the Mojo bridge and returns 402 before it resolves a provider, including when `stream` is true.

## Token spend recording

After a successful chat completion, both servers add `usage.total_tokens` to that virtual key's `budget_used`. A stream counts the latest usage object in the forwarded chunks; the bridge asks the upstream for one by setting `stream_options.include_usage`. If a stream ends without a usage object or the client disconnects before the terminal usage chunk, the gateway still settles tokens from the last observed usage or estimates prompt tokens plus streamed output deltas, and records spend marked `estimated` and/or `cancelled` in ledger metadata. A client disconnect keeps the trace outcome `cancelled` while cost still settles. If the spend ledger is unavailable, pre-dispatch budget checks fail closed (`503 limits_unavailable`), and post-response settlements are durably spooled and retried idempotently. Nothing is recorded for the root key or for a pre-first-frame upstream failure. The FastAPI dev server calls the same helpers as the Mojo bridge and dialect pipeline, including when `stream` is true.

## Per-key request rate

`rpm_limit` and `tpm_limit` on a virtual key are per-minute caps enforced with Redis weighted sliding windows. RPM counts requests; TPM charges a conservative admission estimate of prompt tokens plus requested maximum output tokens (or the route/default output ceiling). The bridge checks them after the token budget and USD cost cap, and before any provider call. A denial is HTTP 429 `rate_limited`, with `retry-after` / `retry-after-ms` set to the time left in the current one-minute window; TPM denials also carry `x-og-limit-scope: key`, `x-og-limit-kind: tpm` and `error.limit: {"scope":"key","window":"tpm"}`. Both checks are no-ops when the key has no limit or when `REDIS_URL` is unset. Admission and bucket increment run in one atomic Redis Lua script, so concurrent replicas cannot both pass at the boundary and rejected requests do not increment the bucket (a rejected retry cannot extend its own lockout). If Redis errors, `RATE_LIMIT_FAILURE_MODE` chooses `fail-open` (default: warn and admit) or `fail-closed` (warn and reject with 429). The FastAPI dev server and dialect pipeline call the same helpers, including when `stream` is true, so a limited key is 429 rather than 503 when the upstream key is unset. The root key has no limits.

## Legacy virtual-key auth

Legacy `virtual_keys` rows are looked up live on every request rather than cached in-process. Spend updates, budget exhaustion, model restrictions and revocations therefore take effect immediately instead of after a staleness window. Control-plane inference keys are also checked live (including workspace pause and role/owner status).

## Provider fallback and failure classes

Fallback is scoped to structured failure classes: `rate-limited`, `timeout`, `provider-unavailable`, `transport-error` and `context-length-exceeded` (including structured provider 404 route/model errors and `context_length_exceeded`). Message text never decides fallback; unstructured 404s and private/permission/resource errors never fall back.

`MAX_NATIVE_ATTEMPTS` (or `x-og-max-attempts`) caps native provider attempts per request at `1`–`16` (`1` disables fallback). Transient retries use jittered exponential backoff (250 ms base, 8 s cap, 25% jitter) and honour upstream `Retry-After` / `retry-after-ms` within the per-request retry budget; attempt records in traces carry `retry_wait_ms`, `retry_wait_source`, `retry_after_seconds` and skipped-hint reasons. Continuation requests retry the same provider up to 3 times for prompt-cache affinity before moving on. Non-continuation requests only retry the final remaining target, so provider fallback is not amplified. Self-contained text requests pre-filter router members by context window. Provider/deployment health uses a shared process-wide closed/open/half-open circuit breaker that ignores caller-attributable failures and lets an open sole target remain available as a last resort. See [docs/routing.md](routing.md) for the failure-class table, attempt rules and examples.

## Per-key token rate

`tpm_limit` on a virtual key is a tokens-per-minute cap. The bridge checks it after the per-key RPM limit and before any provider call. A denial is HTTP 429 and the message includes `rate limit` and `tpm`. The check is a no-op when the key has no `tpm_limit`, or when `REDIS_URL` is unset. If Redis errors, `RATE_LIMIT_FAILURE_MODE` decides: `fail-open` (default) admits the request and `fail-closed` rejects it.

The reservation is an upper bound, the same bias as the cost cap. Prompt tokens are the JSON length of `messages` divided by 4, and at least 1. Completion tokens are the larger of the request's `max_tokens` and `max_completion_tokens`, otherwise the route's `max_output_tokens`, otherwise 4096. The cost cap counts them the same way. An admission adds that estimate to a weighted sliding window. A denial adds nothing. Actual `usage` is not added on top, so the window can sit above the real spend. The buckets are separate from the RPM buckets. The FastAPI dev server calls the same helper, including when `stream` is true, so a limited key is 429 rather than 503 when the upstream key is unset. The root key has no `tpm_limit`.

## Provider fallback

When the primary provider returns a retryable failure (`5xx`, `429`, connection or timeout), or a stream closes with no data, the gateway moves to the next target. Non-retryable failures (4xx other than 429) surface immediately: the request is broken, not the provider. `MAX_NATIVE_ATTEMPTS` caps attempts per request, `RETRY_SAME_TARGET_ATTEMPTS` adds bounded backoff retries on the final target, and provider health cooldowns skip targets that keep failing.

Streaming falls back only before the first frame is queued. Both servers wait for that frame before answering, so a stream that never starts is a JSON error, not a 200. The wait is capped at twice `DEFAULT_TIMEOUT` plus 5 seconds across all attempts, keep-alive comments included; at the cap the upstream read is cancelled and the client gets `upstream_timeout`. Mid-stream errors are never retried: the client gets an error event and `[DONE]` (see [upstream failure codes](#upstream-failure-codes)).

## Request traces and OpenTelemetry

Metadata traces are recorded by default for authenticated chat requests. Prompt, response and tool text is captured only when `TRACE_CAPTURE_TEXT=true` and the request sends `x-og-trace-text: true`. Requests can opt out entirely with `x-og-trace: false`. Session, project and tags use `x-og-session-id`, `x-og-project` and `x-og-tags`. Traces use embedded SQLite by default, or shared Postgres when `DATABASE_URL` is set, and retention deletes oldest beyond age/bytes/count limits. See [docs/observability.md](observability.md) for the full capture contract, admin observability endpoints, OTLP export/named drains, write-only OTLP ingest, control-plane audit log, privacy review and backup guidance. Trace storage and export failures mark observability state `degraded`/log warnings and never fail model requests.

## Request id

Both servers set the same id in `X-Request-Id`, `Request-Id` and `X-OG-Request-Id` on every HTTP response, including `/health`, `/metrics`, JSON errors, and SSE streams. A valid inbound `X-Request-Id` (1–128 characters from `A-Z a-z 0-9 . _ : + / = -`) is echoed; invalid or overlong values are replaced with a generated id. When the header is missing, the server generates `req-` plus a monotonic counter (`time.perf_counter_ns` on FastAPI, flare's `perf_counter_ns` on Mojo). The value is a correlation header only; it is not added to the OpenAI error envelope and is not used as the trace storage primary key (traces use a server-generated key, so clients cannot overwrite another request's trace).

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

`opengateway_tokens_total` counts `usage.total_tokens` from a successful FastAPI chat completion, labelled by the request `model` when that model is configured in `ROUTES_JSON`/`MODELS_JSON` (unknown names collapse to `other` to bound label cardinality). A missing or zero total adds nothing. A stream the client closes before it finishes adds nothing. Failed requests add nothing. `ENABLE_METRICS=false` leaves the counter at zero.

The Mojo binary also serves `GET /metrics`, with flare's series (`flare_http_requests_total`, `flare_http_request_duration_seconds`, plus the in-flight gauge and error counter). Those HTTP names are not the same series. The scrape appends `opengateway_tokens_total`, the same series name as FastAPI, counted by the Mojo bridge from `usage.total_tokens` on a successful chat completion and labelled by the request `model`. A missing or zero total adds nothing. A stream the client cancels before it finishes adds nothing. A request that fails before a completion is returned adds nothing. A stream that already carried a usage object and then fails mid-flight still counts that total, matching the FastAPI server. `ENABLE_METRICS=false` disables the Mojo `/metrics` route (coded 404) and stops bridge token counting, matching FastAPI. Worker threads share one process-wide counter.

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
