# Request traces and privacy

OpenGateway records per-request **metadata traces by default** and captures
prompt/response/tool text only with an explicit server allow-list **and** a
per-request opt-in. ADR-010 is implemented across issues #141 (trace store,
capture and retention) and #142 (OpenTelemetry OTLP/HTTP export and named
drains, write-only OTLP ingest, and the separate control-plane audit log).

## What is recorded

For every authenticated `POST /v1/chat/completions` (unless opted out or
recording is disabled):

- request id, timestamp, wall-clock timings and per-attempt durations
- model, provider, primary provider, and whether a fallback served the request
- per-attempt outcomes, error types and error codes (fallback attempts included)
- authenticating key id and a **masked** key (for example `sk-roo...9876`),
  plus workspace when available
- session/trajectory id, project name, and tags
- token counts (prompt, completion, total), computed cost in USD
- error code/message and HTTP status for failed requests
- tool/function names declared in the request
- guardrail findings (`rule_id`, `plugin`, `stage`, `mode`, `action`, short
  non-content `detail`); a blocked request records `error_code:
  guardrail_blocked`
- `stream` flag and outcome (`success`, `error`, or `cancelled`)

Prompt/response/tool **text** (`prompt_text`, `response_text`, `tool_text`)
is recorded only when `TRACE_CAPTURE_TEXT=true` **and** the request sends
`x-og-trace-text: true`. The authenticating API key is always masked; raw
keys and provider keys are never stored in traces.

## Request headers

| Header | Effect |
|---|---|
| `x-og-trace: false` | Per-request opt-out. Disables all recording, metadata and text, for that request. Checked after authentication. |
| `x-og-trace-text: true` | Request opt-in for text capture. Still requires `TRACE_CAPTURE_TEXT=true` on the gateway. |
| `x-og-session-id: <id>` | Groups requests into a session/trajectory. |
| `x-og-project: <name>` | Project label for the request. |
| `x-og-tags: a,b,c` | Comma-separated tags (deduplicated, max 32). |
| `x-request-id: <id>` | Request-id echo/correlation only. Inbound values are limited to 128 safe characters; invalid values are replaced with a generated id. Traces are stored under a server-generated collision-safe key, not the client header. |

## Configuration

| Variable | Default | Description |
|---|---|---|
| `TRACE_ENABLED` | _(unset, enabled)_ | Global recording switch. When set to `true` or `false` it **pins** recording; the runtime API toggle returns `409 setting_pinned`. When unset, recording defaults on and the dashboard/runtime toggle is allowed. |
| `TRACE_CAPTURE_TEXT` | `false` | Server permission for text capture. Requests must also send `x-og-trace-text: true`. |
| `TRACE_STORE` | `auto` | `auto`, `sqlite`/`embedded`/`local`, or `postgres`. `auto` picks Postgres when `DATABASE_URL` is set, otherwise SQLite. |
| `TRACE_DB_PATH` | `.opengateway/traces.sqlite3` | Embedded SQLite database path. Parent directories are created on first use. |
| `TRACE_RETENTION_DAYS` | `30` | Delete traces older than this many days. |
| `TRACE_RETENTION_BYTES` | `536870912` (512 MiB) | Delete oldest traces until stored payload bytes fit this cap. |
| `TRACE_RETENTION_MAX_COUNT` | _(unset)_ | Optional maximum number of traces; delete oldest beyond it. |
| `TRACE_SWEEP_INTERVAL_SECONDS` | `0` | Minimum interval between write-triggered retention sweeps. `0` (default) sweeps on every write; set a positive interval to throttle write-triggered sweeps. |
| `RETENTION_SWEEP_INTERVAL_SECONDS` | `60` | Background retention sweep timer run in every replica at startup and periodically even when no writes occur (applies to trace and audit stores; `0` disables the timer but startup sweep still runs). |
| `TRACE_RECORDING_REFRESH_SECONDS` | `1` | How often each replica reloads the shared runtime recording toggle from the trace store. |

Retention deletes oldest first by age, then count, then byte size. A
trace's stored bytes are the serialised JSON payload size.

## Storage and per-replica behaviour

- **Embedded SQLite** is the default. It is local to the process/replica.
  Each replica records only its own traffic unless replicas share the
  database file (not recommended on network filesystems).
- **Postgres** is used when `DATABASE_URL` is configured (or
  `TRACE_STORE=postgres`). It creates the `trace_entries` table once per store
  instance and is shared across replicas. Synchronous trace/audit/response
  store calls made from inside an async handler dispatch to a dedicated
  storage event-loop thread instead of calling `asyncio.run` in the running
  loop; SQLite writes are insert-or-ignore, and Postgres writes use
  `ON CONFLICT DO NOTHING` so a trace record cannot overwrite another one.
- The runtime recording toggle is persisted in the shared trace store and
  refreshed by each replica (`TRACE_RECORDING_REFRESH_SECONDS`), so a
  dashboard toggle propagates across Postgres-backed replicas. Pin recording
  per deployment with `TRACE_ENABLED` when replicas must always share a fixed
  state. Background retention sweeps also run on a timer at startup and
  periodically, independent of writes, in every replica.
- Trace writes, reads and sweeps are best-effort. A storage failure is
  logged and flips observability state to `degraded`; it never fails the
  model request. Failed requests still return their normal provider
  response or coded error envelope.

## Observability API

`GET /observability/status` is unauthenticated like `/health` and
`/metrics`. Trace lookup, listing, session view and the recording toggle
require an admin key (`Authorization: Bearer <admin-key>`):

| Endpoint | Purpose |
|---|---|
| `GET /observability/status` | `{state: "ok" \| "degraded" \| "disabled", recording, pinned, runtime_toggle_allowed, text_capture_enabled, backend, retention, last_error, per_replica, runtime_toggle_scope}`. `per_replica` reflects a per-replica SQLite store; the runtime toggle itself is persisted in the store. |
| `GET /observability/traces?limit=50&session_id=&project=&model=&outcome=&status_code=` | Recent traces, newest first, without captured text. |
| `GET /observability/traces/{request_id}` | Full trace for one request id (including captured text when opted in). Lookup also accepts the internal trace key; scoped principals receive `404 not_found` for traces outside their workspace. |
| `GET /observability/sessions/{session_id}` | All traces grouped by session/trajectory id. |
| `POST /observability/trace-recording` | Body `{"enabled": true\|false}`. Changes the runtime toggle when `TRACE_ENABLED` is unset; returns `409 setting_pinned` when env pins it. |

State meanings:

- `ok`: recording enabled and the store is healthy.
- `degraded`: recording enabled, but a store write/read/sweep/init failed.
  `last_error` carries the last failure's exception class; the message is in the server log.
- `disabled`: recording is off (`TRACE_ENABLED=false` or runtime toggle off).

The status body from #142 also carries `export` (configured collector and
drain destinations, timeout, in-flight limit, send/drop/failure counters,
without header values), `ingest` (`enabled`, `token_configured`) and
`audit` (`state`, `enabled`, `backend`, retention, `last_error`).

## OpenTelemetry export (OTLP/HTTP)

Every stored trace can be exported as OTLP/HTTP JSON to a collector and/or
named LLM-observability drains. Configuration is standard OpenTelemetry
plus a few bounded-export controls:

| Variable | Default | Description |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | _(unset)_ | Base collector URL. `/v1/traces` is appended unless the path already ends with it. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | _(unset)_ | Exact traces URL; wins over the base endpoint (again `/v1/traces` is appended unless already present). |
| `OTEL_EXPORTER_OTLP_HEADERS` | _(unset)_ | Comma-separated URL-encoded `key=value` headers for the collector. |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | _(unset)_ | Traces-specific headers merged over the generic headers. |
| `OTEL_SERVICE_NAME` | `opengateway` | `service.name` resource attribute. |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | `10000` (ms) | Per-destination collection timeout. Standard milliseconds; capped at 10 seconds. |
| `OTEL_EXPORTER_OTLP_TIMEOUT_SECONDS` / `OTEL_EXPORT_TIMEOUT_SECONDS` / `OTEL_EXPORT_TIMEOUT` | `10` (s) | Seconds-based timeout override; also capped at 10 seconds. |
| `OTEL_MAX_INFLIGHT` / `OTEL_EXPORT_MAX_INFLIGHT` | `64` | Maximum concurrent destination exports across the process; capped at 64. |
| `OTEL_SDK_DISABLED` | `false` | Disable all OTLP export. |
| `OTEL_DRAINS` | _(all resolvable)_ | Optional comma-separated allow-list of named drains (aliases such as `newrelic` and `wandb` are accepted). |

Export is **best-effort and non-blocking**. Each trace is handed to a
bounded background worker pool; when the in-flight limit is reached, or a
destination exceeds the timeout, that export is dropped and logged rather
than delaying the model request. Export failures never fail requests or
mark the request outcome as failed. `TRACE_ENABLED=false`, the runtime
recording toggle, and per-request `x-og-trace: false` all disable export
for the affected request. Ingested OTLP spans are not re-exported, so a
collector loop cannot form.

### Spans, attributes and privacy

- Span name: `llm <provider>/<model>` (for example
  `llm openai/gpt-4o-mini`). One span is emitted per provider attempt,
  including failed attempts before a fallback. All attempts of a request
  share the same OTLP `traceId` (derived from the gateway request id) and
  carry the same `gateway.request_id`; each attempt has its own `spanId`.
  Requests rejected before dispatch (routing/auth/budget) still emit one
  span.
- GenAI attributes: `gen_ai.operation.name=chat`, `gen_ai.system` and
  `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`,
  `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
  `gen_ai.usage.total_tokens`, `gen_ai.request.stream` and
  `gen_ai.response.finish_reasons` when known.
- Gateway attributes: `gateway.request_id`, `gateway.session_id`,
  `gateway.project`, `gateway.key_id`, `gateway.key_masked`,
  `gateway.workspace`, `gateway.tags`, `gateway.tool_names`,
  `gateway.prompt_tokens`, `gateway.completion_tokens`,
  `gateway.total_tokens`, `gateway.duration_ms`, `gateway.finish_reason`,
  `gateway.cost_usd`, `gateway.attempt`, `gateway.attempt_count`,
  `gateway.fallback_used`, `gateway.primary_provider`, `gateway.outcome`,
  `gateway.status_code`, `gateway.error_code`, `gateway.stream` and
  `gateway.source`.
- Routing events: every span has a `routing.attempt` event; fallback spans
  add `routing.fallback`; failed attempts add `routing.error`.
- Failed attempts use OTLP status `ERROR` (code `2`) with `error.type`
  and `error.message`, and an event error attribute. Successful spans use
  status `OK` (code `1`).
- **Text**: `gateway.prompt_text`, `gateway.response_text`,
  `gateway.tool_text` (and `gen_ai.prompt` / `gen_ai.completion`) are
  included only when `record.text_captured` is true — i.e. server
  `TRACE_CAPTURE_TEXT=true` **and** request `x-og-trace-text: true`. Off by
  default. When exported, key-like tokens (`sk-...`, `Bearer ...`) are
  masked. The authenticating key is always exported as `gateway.key_masked`
  (never raw), and no provider key or collector header value is placed in
  the payload.

### Named drains

Named drains activate automatically when their required environment
variables are present, and are skipped silently when required values are
missing (optional values only add headers). `OTEL_DRAINS` can restrict the
set. The generic collector config can be used at the same time.

| Drain (`OTEL_DRAINS` name) | Required env | Optional env / headers / default endpoint |
|---|---|---|
| `braintrust` | `BRAINTRUST_API_KEY` (or `BRAINTRUST_API_TOKEN`) | `BRAINTRUST_OTEL_ENDPOINT`, `BRAINTRUST_API_URL`; `Authorization: Bearer`; default `https://api.braintrust.dev/otel/v1/traces` |
| `arize` | `ARIZE_API_KEY` (or `ARIZE_PHOENIX_API_KEY` / `PHOENIX_API_KEY`) | `ARIZE_SPACE_ID`, `ARIZE_PROJECT_NAME`, `ARIZE_OTEL_ENDPOINT`; `api_key`, `Authorization`, optional `space_id` / `project_name`; default `https://otlp.arize.com/v1/traces` |
| `signoz` | endpoint (`SIGNOZ_OTEL_ENDPOINT` / `SIGNOZ_ENDPOINT` / `SIGNOZ_URL`) | optional `SIGNOZ_INGESTION_KEY` / `SIGNOZ_API_KEY` -> `signoz-ingestion-key` header |
| `langsmith` | `LANGSMITH_API_KEY` (or `LANGCHAIN_API_KEY`) | `LANGSMITH_OTEL_ENDPOINT`, `LANGSMITH_ENDPOINT`; `x-api-key`; default `https://api.smith.langchain.com/otel/v1/traces` |
| `langfuse` | `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` | `LANGFUSE_HOST` (default `https://cloud.langfuse.com`), `LANGFUSE_OTEL_ENDPOINT`; Basic auth; default `{host}/api/public/otel/v1/traces` |
| `weave` | `WANDB_API_KEY` (or `WEAVE_API_KEY`) | `WEAVE_OTEL_ENDPOINT`; Basic auth `api:<key>`; default `https://trace.wandb.ai/otel/v1/traces` |
| `galileo` | `GALILEO_API_KEY` | `GALILEO_PROJECT_ID`, `GALILEO_LOG_STREAM_ID`, `GALILEO_OTEL_ENDPOINT`; `Galileo-Api-Key`; default `https://api.galileo.ai/otel/v1/traces` |
| `datadog` | `DD_API_KEY` (or `DATADOG_API_KEY`) | `DD_SITE` (default `datadoghq.com`), `DD_OTEL_ENDPOINT`; `dd-api-key`, `dd-otlp-source`; default `https://otlp.{site}/v1/traces` |
| `honeycomb` | `HONEYCOMB_API_KEY` | `HONEYCOMB_DATASET`, `HONEYCOMB_OTEL_ENDPOINT`; `x-honeycomb-team`, optional `x-honeycomb-dataset`; default `https://api.honeycomb.io/v1/traces` |
| `new-relic` | `NEW_RELIC_LICENSE_KEY` (or `NEW_RELIC_API_KEY`) | `NEW_RELIC_ACCOUNT_ID`, `NEW_RELIC_OTEL_ENDPOINT`; `api-key`; default `https://otlp.nr-data.net:4318/v1/traces` |

Header values and API keys are only sent to their destination and are
never returned by `/observability/status`.

## OTLP/HTTP ingest

External SDKs and OpenTelemetry exporters can send OTLP/HTTP JSON to:

```http
POST /observability/v1/traces
Authorization: Bearer <TRACE_INGEST_TOKEN>
Content-Type: application/json
```

`TRACE_INGEST_TOKEN` (aliases `OBSERVABILITY_INGEST_TOKEN`,
`OTEL_INGEST_TOKEN`) configures a **write-only** token. It is accepted only
on this endpoint; it is rejected with `401 invalid_api_key` on every read
route (`/observability/traces`, `/admin/v1/audit`, etc.). Configure a token
distinct from `ROOT_KEY`. When no token is configured the endpoint rejects
requests with `401 invalid_api_key`. When trace recording is off (global
`TRACE_ENABLED=false` or runtime toggle), the route returns `404 not_found`.
The admin/root key is not accepted as an ingest token.

Validation and response:

- Body size and JSON nesting are bounded by `MAX_JSON_BODY_BYTES` (default
  10 MiB) and `MAX_JSON_DEPTH` (default 64). Body must be a JSON object with a
  `resourceSpans` array; each span needs non-empty `traceId` and `spanId`.
  Missing/unknown fields, malformed JSON, non-array `resourceSpans`, invalid
  spans, over 1000 spans, more than 128 attributes per span, attribute
  nesting deeper than 8, arrays/maps over 128 items or strings over 8192
  characters return `400` (`invalid_json` / `invalid_request`).
- Each span is normalised into the trace store with its raw span/resource/
  scope kept under `otlp`, `source: "otlp"`, and a store key of
  `otlp:<traceId>:<spanId>` (multiple spans from one trace are stored
  individually). Ingested spans are not re-exported. Retention/order uses
  receipt time so replaying historical spans is not immediately swept. The
  batch is persisted off the request event loop and performs one retention
  sweep at the end instead of one per span.
- **Server policy is authoritative.** Prompt/response/tool text
  (`gateway.prompt_text`, `gateway.response_text`, `gateway.tool_text`,
  `gen_ai.prompt`, `gen_ai.completion`) and the corresponding raw span
  attributes are only stored when `TRACE_CAPTURE_TEXT=true`; otherwise they
  are stripped from both the normalised record and `otlp.span`. Client
  `gateway.workspace`, `gateway.key_id`, `gateway.key_masked` and
  `gateway.cost_usd` attributes are ignored. When
  `TRACE_INGEST_WORKSPACE_ID` is configured every ingested span is pinned to
  that workspace; without it ingested spans carry no workspace and are only
  visible to org-wide readers.
- Success returns `200` with `{"partialSuccess": {}, "accepted": n,
  "rejected": 0}`; conversion/storage failures are reported in
  `partialSuccess.rejectedSpans` and `rejected`.

## Control-plane audit log

The separate audit log records **control-plane configuration/access
changes and authentication attempts**, never model request prompts,
responses or provider traffic.

- Events carry `id`, `timestamp` (ISO-8601 UTC), `created_at`, `actor`,
  `action`, `target`, `outcome`, optional `workspace_id` / `request_id`,
  and non-secret `details`.
- Integrated mutations: `credential.create`, `credential.update`,
  `credential.delete` (target = credential name; no credential values are
  recorded) and `observability.trace_recording` (target =
  `trace-recording`).
- Authentication attempts: every failed authentication records
  `auth.failure` (actor is a masked token or `anonymous`, target is the
  path, outcome `denied`); successful authentication on control-plane
  routes records `auth.success` (actor = key id, target = path), except
  reads of the audit log itself so listing does not add a new entry. Valid
  model requests are not audit events.
- Reusable helper for future control-plane endpoints (#138):
  `opengateway.audit.record_audit_event(actor, action, target,
  outcome="success", details=..., workspace_id=..., request_id=...)`.
  Audit writes are best-effort and never fail the operation; failures mark
  audit state `degraded`.

Configuration:

| Variable | Default | Description |
|---|---|---|
| `AUDIT_ENABLED` | `true` | Enable audit recording. `false` disables writes and state is `disabled`. |
| `AUDIT_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise SQLite. `sqlite` / `postgres` override. |
| `AUDIT_DB_PATH` | `.opengateway/audit.sqlite3` | Embedded SQLite audit database path. |
| `AUDIT_RETENTION_DAYS` | `365` | Delete audit events older than this many days. |
| `AUDIT_RETENTION_MAX_EVENTS` | `100000` | Maximum retained audit events; oldest deleted first. Aliases: `AUDIT_MAX_EVENTS`, `AUDIT_RETENTION_EVENTS`. |
| `AUDIT_RETENTION_MAX_COUNT` | _(unset)_ | Optional second count cap; the tighter of count/events wins. |
| `AUDIT_SWEEP_INTERVAL_SECONDS` | `0` | Minimum interval between automatic sweeps (`0` = every write). |

Audit reads are workspace-scoped: workspace-scoped admin keys and
non-org-admin sessions only see events carrying an accessible
`workspace_id`; global/unqualified events require organisation scope.

Read API (admin/root key required; ingest token rejected):

| Endpoint | Purpose |
|---|---|
| `GET /admin/v1/audit?limit=100&actor=&action=&target=` | Audit events, newest first, with column filters. Aliases: `/admin/v1/audit-log`, `/observability/audit`, `/observability/audit-log`. |
| `GET /observability/status` | Includes `audit.state` (`ok` / `degraded` / `disabled`), backend, retention and `last_error`. |

## Privacy considerations

- **Defaults are private.** No prompt, response or tool text is stored
  unless the operator enables `TRACE_CAPTURE_TEXT` and the caller sends
  `x-og-trace-text: true`. Metadata still includes model, key id/masked
  key, tokens, cost, tags/session and error codes.
- **Captured text is sensitive.** When enabled, administrators with an
  admin key can read it through the trace API and anyone with database or
  backup access can read it. Treat trace storage as sensitive data:
  encrypt disks/backups, restrict database access, and set retention as
  short as operationally acceptable.
- **Opt-out is per request.** Clients handling sensitive content should
  send `x-og-trace: false`; this suppresses metadata and text for that
  request. Unauthenticated requests are rejected before tracing and are
  not recorded.
- **Key masking.** Only the key id and masked authenticating key are
  stored. Provider API keys are never copied into traces.
- **Logs are separate.** Structured request logs and upstream error
  logging exist independently of the trace store and may contain error
  bodies, upstream detail or request metadata. Disabling or opting out
  of traces does not disable logs; apply the same privacy review to log
  aggregation and retention.

## Backups

Traces and the control-plane audit log are part of the operational
dataset when retention is used for debugging, spend review or change
accountability:

- **SQLite:** include both the `TRACE_DB_PATH` database and the
  `AUDIT_DB_PATH` database (and their `-wal`/`-shm` files when present) in
  the backup scope. Stop the gateway or use the SQLite backup API /
  `.backup` for a consistent snapshot; copying only the main file while
  WAL writes are active can lose recent traces/audit events.
- **Postgres:** include the `trace_entries` table and the `audit_log` table
  in normal database backups and restores. Captured text, if enabled,
  inherits the backup encryption and access controls of the database;
  audit events contain actor/action/target metadata but never provider
  credential values or model prompts.
- **Restore and retention:** after restoring, let the normal sweepers
  enforce trace age/byte/count caps and audit age/event/count caps on the
  next write (or run a periodic sweep in your operations job). Backups may
  outlive the retention window, so apply matching expiry to backups that
  contain captured text or audit history.
- **Per-replica SQLite backups** must cover each replica's local files
  separately; use Postgres when one shared, backed-up trace/audit history
  is required.
