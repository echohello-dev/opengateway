# Request traces and privacy

OpenGateway records per-request **metadata traces by default** and captures
prompt/response/tool text only with an explicit server allow-list **and** a
per-request opt-in. This is the local trace store from ADR-010 and issue
#141; OpenTelemetry export/ingest and the control-plane audit log are
separate issues.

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
| `x-request-id: <id>` | Existing request-id echo; also the trace lookup key. Generated when absent. |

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
| `TRACE_SWEEP_INTERVAL_SECONDS` | `0` | Minimum interval between automatic retention sweeps. `0` (default) sweeps on every write; set a positive interval to throttle sweeps. |

Retention deletes oldest first by age, then count, then byte size. A
trace's stored bytes are the serialised JSON payload size.

## Storage and per-replica behaviour

- **Embedded SQLite** is the default. It is local to the process/replica.
  Each replica records only its own traffic unless replicas share the
  database file (not recommended on network filesystems).
- **Postgres** is used when `DATABASE_URL` is configured (or
  `TRACE_STORE=postgres`). It creates the `trace_entries` table on first
  use and is shared across replicas.
- The runtime recording toggle is **process-local** and resets on restart.
  Pin recording per deployment with `TRACE_ENABLED` when replicas must
  agree. A dashboard toggle only applies to the replica that served it.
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
| `GET /observability/status` | `{state: "ok" \| "degraded" \| "disabled", recording, pinned, runtime_toggle_allowed, text_capture_enabled, backend, retention, last_error, per_replica}`. |
| `GET /observability/traces?limit=50&session_id=&project=&model=&outcome=&status_code=` | Recent traces, newest first, without captured text. |
| `GET /observability/traces/{request_id}` | Full trace for one request id (including captured text when opted in). |
| `GET /observability/sessions/{session_id}` | All traces grouped by session/trajectory id. |
| `POST /observability/trace-recording` | Body `{"enabled": true\|false}`. Changes the runtime toggle when `TRACE_ENABLED` is unset; returns `409 setting_pinned` when env pins it. |

State meanings:

- `ok`: recording enabled and the store is healthy.
- `degraded`: recording enabled, but a store write/read/sweep/init failed.
  `last_error` carries the last failure summary.
- `disabled`: recording is off (`TRACE_ENABLED=false` or runtime toggle off).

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

Traces are part of the operational dataset when retention is used for
debugging or spend review:

- **SQLite:** include the `TRACE_DB_PATH` database (and its `-wal`/`-shm`
  files when present) in the backup scope. Stop the gateway or use the
  SQLite backup API / `.backup` for a consistent snapshot; copying only
  the main file while WAL writes are active can lose recent traces.
- **Postgres:** include the `trace_entries` table in normal database
  backups and restores. Captured text, if enabled, inherits the backup
  encryption and access controls of the database.
- **Restore and retention:** after restoring, let the normal sweeper
  enforce age/byte/count caps on the next write (or run a periodic sweep
  in your operations job). Backups may outlive the retention window, so
  apply matching expiry to backups that contain captured text.
- **Per-replica SQLite backups** must cover each replica's local file
  separately; use Postgres when one shared, backed-up trace history is
  required.
