# Architecture

OpenGateway is a multi-dialect LLM gateway. It exposes OpenAI Chat
Completions (`POST /v1/chat/completions`), OpenAI Responses
(`POST /v1/responses`), Anthropic Messages (`POST /v1/messages` and
`/v1/messages/count_tokens`), Gemini GenerateContent
(`/v1/models/{model}:generateContent`, `:streamGenerateContent?alt=sse`,
`:countTokens`) with limited Gemini Files endpoints, model discovery
(`GET /v1/models` and `GET /v1/models/{model}`), and a management control
plane under `/admin/v1` (workspaces, roles, API keys and
review-before-apply; see [control-plane.md](control-plane.md)), plus
`/health` and `/metrics`, and dispatches requests to upstream providers
based on the requested model. See [dialects.md](dialects.md) for the
multi-dialect surface and [models.md](models.md) for canonical IDs, the
catalogue and provider routing order.


This document describes the runtime architecture, the dual-server
design (Python FastAPI + Mojo on flare), and the boundaries between
them.

## High-level request flow

```mermaid
flowchart TD
    client["OpenAI-compatible client<br/>curl, openai-python, SDK, internal app"]
    client -->|"POST /v1/chat/completions<br/>Bearer sk-og-token"| fastapi["FastAPI app<br/>opengateway.main<br/>Python, uvicorn, asyncio"]
    client -->|"POST /v1/chat/completions<br/>Bearer sk-og-token"| flare["flare server<br/>opengateway.mojo.main<br/>Mojo, static binary or pixi run"]
    fastapi --> providers["opengateway.providers.*<br/>Python adapters, async<br/>openai.py / anthropic.py native Messages<br/>hosted registry / local servers<br/>bedrock.py planned"]
    flare --> providers
    providers --> upstream["Upstream LLM API<br/>OpenAI / Anthropic / hosted / local / Bedrock"]
```

Both servers implement the same endpoint contract, share the same
provider adapters, and share the same auth and config layers. Both
set the same request id in `X-Request-Id`, `Request-Id` and
`X-OG-Request-Id` on every HTTP response: the Mojo server's
`GatewayRoutes` handler computes it once and passes it to the bridge so
error bodies, traces and response headers agree, and the FastAPI server
echoes an inbound id or generates `req-` plus a monotonic counter. See
[docs/configuration.md](configuration.md#request-id). A
deployment chooses one or the other at startup: production ships the
Mojo static binary as the image entrypoint (`Dockerfile`), while
`uv run opengateway` brings up the FastAPI dev server for working on the
bridge or a provider adapter.

## Why two servers?

The two servers are not redundant — they optimise for different
constraints.

| Concern | FastAPI server | Mojo (flare) server |
|---|---|---|
| Language | Python | Mojo |
| Runtime | asyncio on uvicorn | sync handlers on thread-per-core reactor |
| Type system | Pydantic runtime validation | Compiled, monomorphised, with typed extractors |
| Build artefact | Python source and dependencies | Mojo binary with the Python bridge and its dependencies |
| Ecosystem | Full Python ecosystem (httpx, asyncpg, redis, structlog) | Mojo stdlib + flare; Python libs reachable via PythonObject bridge |
| Maturity | Production-proven (700+ contributors) | Young (3 contributors, v0.8.0) |
| Cold start | ~1.5 s (interpreter startup) | <50 ms (static binary) |
| Throughput (local bench) | ~12 k req/s | ~240 k req/s (flare_mc_static) |
| Ideal use | Local development and debugging in Python | Default server for local runs and containers |

[ADR-003](../adr/003-mojo-default.md) explains the choice of Mojo as the default.
The [Dockerfile](../Dockerfile) builds the Mojo binary in a separate stage.
The runtime stage uses `python:3.12-slim` and installs the bridge dependencies
with pip. Include those packages and Python when patching the image.

Flare supplies the HTTP middleware and streaming support.

1. The middleware stack includes `CatchPanic`, `RequestId`, `StructuredLogger`,
   `Compress`, `Metrics`, `RateLimit` and `CircuitBreaker`.
2. Typed extractors such as `PathInt` and `HeaderStr` handle request fields.
   The gateway uses a `ChunkSource` to stream events from the Python bridge.

The FastAPI server stays as the Python-only dev path (`uv run opengateway`)
for local iteration on the bridge or a provider adapter. The boundary
with Python is unchanged: provider SDKs, auth, settings, anything
stateful all stay in the bridge.

## Where the Mojo ↔ Python boundary lives

The Mojo layer owns transport and routing:
- HTTP parsing, request-id ownership, response serialisation
- Route classification and dispatch (`opengateway/mojo/routes.mojo` +
  `GatewayRoutes` in `opengateway/mojo/main.mojo`)
- Middleware composition
  (`CatchPanic → AppShell → Metrics → RateLimit → StructuredLogger → Compress → GatewayRoutes`)
  so every non-`/metrics` request is measured, rate-limited, logged and
  compressed
- Native `/health` and `/metrics` responses (honouring
  `ENABLE_METRICS=false` like FastAPI)
- Connection management (TLS, keep-alive, graceful drain)
- Static binary deployment

The Python layer owns business logic:
- Auth (`opengateway.mojo_bridge.auth` and `opengateway.mojo_bridge.dialects.auth`)
- Request validation (`opengateway.mojo_bridge.chat` / `dialects.py`)
- Provider dispatch (`opengateway.mojo_bridge.chat._load_provider_class`)
- Provider calls (`opengateway.providers.*`)
- Settings, observability, control plane, SCIM, budgets, alerts and anything
  else stateful

The boundary is a single synchronous function call from Mojo into
Python returning an envelope dict `{"status": <int>, "body": <json str>,
"headers": [[name, value], ...]}` (or `{"status": 200, "handle":
StreamHandle}` for SSE) so the Mojo handler never has to catch Python
exceptions itself.

## Mojo parity contract

The default production server is the Mojo binary, so every FastAPI route
must be reachable through Mojo with the same method, status, auth order,
error envelope and response headers. The route table in
`opengateway/mojo/routes.mojo` classifies paths into:

| Mojo category | Paths | Owner |
|---|---|---|
| Native health | `/health` (GET) | Mojo native, no Python call |
| Native metrics | `/metrics` (GET) | flare `Metrics` + bridge token counter; `ENABLE_METRICS=false` → coded 404 |
| Chat completions | `/v1/chat/completions` (POST) | `mojo_bridge.handle_chat_completions_mojo` (unary + SSE) |
| Limits | `/v1/limits` (GET) | `mojo_bridge.handle_limits` |
| Dialects + discovery | `/v1/responses*`, `/v1/messages*`, `/v1/models*`, `/upload/*`, `/v1/files*` | `mojo_bridge.handle_http_request_mojo` (streaming-capable; raw bytes preserved for binary uploads) |
| Management / long-tail | `/dashboard*`, `/admin/v1*`, `/observability*`, `/scim/v2*`, `/v1/alerts*`, `/v1/routers/*/explain`, `/openapi.json`, `/docs*`, `/redoc` | in-process FastAPI ASGI bridge (`handle_dashboard_request_mojo`), forwarding request id, auth/session, accept, content-type, ingest token, API key and public Host/scheme |
| Fallback | unknown paths, exotic methods (e.g. HEAD) | in-process FastAPI ASGI bridge so 404/405/Allow/dialect errors match exactly |

Request headers forwarded end-to-end on the relevant routes:
`Authorization`, `X-API-Key`, `X-Goog-API-Key`, `Anthropic-Version`,
`Anthropic-Beta`, `X-OG-Fidelity`, `X-OG-Trace`,
`X-OG-Trace-Text`, `X-OG-Session-ID`, `X-OG-Project`, `X-OG-Tags`,
`X-OG-Provider`, `X-OG-Provider-Order`, `X-OG-Max-Attempts`,
`X-Goog-Upload-File-Name`, `Content-Type`, `Accept`, `Host`,
`X-Forwarded-Proto`, `X-Request-Id`, `X-OG-Session`,
`X-OG-Ingest-Token`.

The contract is enforced by:
- `tests/test_mojo_parity.py` — Python mirror of the Mojo classifier
  cross-checked against every FastAPI route/method, plus bridge handler
  parity, binary/UTF-8 body transport, workspace credential threading
  and Host forwarding.
- `opengateway/mojo/test_routes.mojo` — Mojo-side classifier tests run
  with `bash scripts/mojo-test.sh`.
- CI builds `opengateway/mojo/main.mojo` and runs the Mojo tests as
  blocking steps in the Mojo job and required convergence check.

One deliberate transport difference remains: Mojo applies `Compress`
(gzip/brotli) and flare's `RateLimit` admission gate to all non-`/metrics`
traffic, while FastAPI does not include those middleware. Metrics
exposition series names also differ (`flare_http_*` on Mojo vs
`opengateway_http_*` on FastAPI); both expose `opengateway_tokens_total`.
Mojo forwards `Content-Type`/`Content-Encoding` to the Python bridge so
request media-type and decompression limits match FastAPI; management routes
are dispatched through the in-process FastAPI app. Guardrails, outbound SSRF
validation and request safeguards live in shared Python modules (see
[guardrails.md](guardrails.md) and [capabilities.md](capabilities.md)).
All other status/body/error/header contracts are documented and tested.

```mermaid
sequenceDiagram
    participant M as Mojo handler
    participant P as Python bridge
    M->>P: check_authorization(headers.get("authorization"))
    Note over P: authenticate_authorization()
    P-->>M: envelope dict, 401 stops here
    M->>M: req.text()
    M->>P: handle_chat(payload, auth_header, provider_module)
    Note over P: authenticate_authorization()
    Note over P: _validate_request(body)
    Note over P: _enforce_model_access(...) and _enforce_budget(...)
    Note over P: asyncio.run(_run_completion(...)) calls provider.chat(...)
    P-->>M: envelope dict with status and body
    M->>M: json_loads(body_text), ok_json(body_json)
```

The Mojo layer never calls `httpx`, `asyncpg`, or any async Python
library directly. Every async provider call goes through
`asyncio.run` inside the bridge, which is acceptable because the
Mojo layer does not own an event loop — each request gets its own
short-lived loop on the bridge thread.

### Streaming

For `stream: true` the bridge validates synchronously (so 4xx/5xx
fail before SSE headers are written), then spawns a pump thread per
request that drives `provider.chat_stream` and pushes OpenAI-shaped
SSE frames into a bounded `queue.Queue` (maxsize 64). The Mojo
handler wraps the returned `StreamHandle` in a `ChunkSource`
(`PythonQueueSource` in `opengateway/mojo/main.mojo`) and serves it
via flare's `stream_response`, which frames each chunk as HTTP/1.1
chunked transfer-encoding (or h2 DATA frames) with the canonical SSE
headers. The queue's bound couples upstream reads to downstream drain;
client disconnect flips the request `Cancel` token, the source calls
`handle.cancel()`, and the pump unwinds between frames.

The trade-off: `PythonQueueSource.next` blocks the flare worker up to
500 ms per pull, so a worker serves one streaming request at a time —
the same blocking profile as the non-streaming path. Size
`num_workers` for concurrent streaming load. The flare-native upgrade
(`serve_streaming` + `UpstreamChunkSource` over a UDS) removes the
blocking pull and is tracked as a follow-up in ADR-003.

## Building and testing Mojo locally

The pinned Mojo CLI (`1.0.0b2`) has no `mojo test` subcommand. Use the
repo tasks instead:

```bash
pixi run -e mojo bash scripts/mojo-test.sh   # all opengateway/mojo/test_*.mojo
pixi run -e mojo mojo build -I . opengateway/mojo/main.mojo -O3 -D ASSERT=none -o dist-mojo/opengateway-mojo
```

If `.pixi/envs/mojo` already contains the built `flare` package and
`libsimdjson_wrapper.so` (as in a warm developer checkout), the direct
`mojo build` command works without rebuilding flare. A cold `pixi
install -e mojo` compiles flare's simdjson FFI wrapper; if that step
reports `simdjson.h: std::inserter` missing, the environment picked a
simdjson header older than 4.6.6 (which includes `<iterator>` before
using `std::inserter`) or a stale wrapper. Rebuild the wrapper with the
pinned env (`bash .pixi/envs/mojo/lib/mojo/json/cpu/simdjson_ffi/build.sh`,
or pass `-include iterator` to `clang++`/`g++` in that script) or reuse
the prebuilt env. Do not use `mojo test`; Mojo b2 rejects it.

The reactor runs worker threads while `serve()` has released the main
thread's CPython GIL. `GatewayRoutes`, `PythonQueueSource` and the
`/metrics` token-counter bridge call therefore bracket every PythonObject
operation with `PyGILState_Ensure` / `PyGILState_Release` (resolved from
the loaded libpython via `OwnedDLHandle`). Keep that discipline for any
new Mojo handler that touches Python.

## Adding a provider

To add a new provider (Bedrock, Mistral, etc.):

1. Add the API key to `Settings` in `opengateway/config.py`.
2. Implement `BaseProvider` in `opengateway/providers/<name>.py`.
3. Add the prefix to `PREFIX_TO_MODULE` in `opengateway/catalogue.py` and
   mirror it in `tests/test_mojo_bridge.py`'s `_route_model` drift guard
   (the bridge imports the catalogue table, so Mojo does not duplicate it).
   Per-model overrides belong in `ROUTES_JSON`, not in that prefix table.
4. Add an entry to the README provider matrix.

The Python bridge dynamically imports the provider module by string
name, so the Mojo layer never needs to know provider-specific code.

## Adding a route

For both servers:

- FastAPI: add a `@app.<method>` decorator in `opengateway/main.py` (or a
  router included by it).
- Mojo: add the path to `classify_path` in `opengateway/mojo/routes.mojo`.
  Hot paths get a dedicated branch in `GatewayRoutes._dispatch`; everything
  else can return `ROUTE_FASTAPI` and go through the in-process ASGI
  bridge, which preserves auth/RBAC/status/error shapes automatically.
- Add the literal to `_MOJO_ROUTE_LITERALS` /
  `tests/test_mojo_parity.py` and a classifier case in
  `opengateway/mojo/test_routes.mojo`; the parity test fails if any
  FastAPI route falls into `ROUTE_NOT_FOUND`.

Keep handlers thin and delegate business logic to
`opengateway.mojo_bridge`. No model/business rule should be duplicated in
Mojo; Mojo owns transport and routing, Python owns state and provider
calls.

Chat failures use one envelope on both servers:
`{"error": {"message": "<text>", "type": "<kind>", "param": null, "code": "<code>"}}`.
`opengateway/errors.py` owns the stable code table, the retry headers
and the dialect-native envelope builders (OpenAI, Anthropic, Gemini).
The Mojo handler passes the raw body and `Authorization` header to
`bridge.handle_chat_completions`, which authenticates before it parses
the body. The codes, statuses and retry rules are listed in
[docs/errors.md](errors.md).

## Deployment shapes

| Shape | Command | Notes |
|---|---|---|
| **Mojo (default)** | `pixi run -e mojo mojo run opengateway/mojo/main.mojo` | Run the flare server locally |
| **FastAPI (dev)** | `uv run opengateway` | Debug the bridge or adapters in Python on :8080 |
| **Edge / serverless** | `pixi run -e mojo mojo build -I . opengateway/mojo/main.mojo -O3 -D ASSERT=none` then `./main` | Static binary, no venv |
| **Docker image** | `docker build --platform linux/amd64 -t opengateway:mojo .` | Build from the root Dockerfile with `opengateway-mojo` as the entrypoint |
| **Docker Compose** | `docker compose up --build` | Run the Mojo gateway with Postgres and Redis |

See `docs/release-process.md` for the full release flow and
`docs/mojo-python-ai-gateway.md` for the design rationale.
