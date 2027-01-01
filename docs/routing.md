# Declarative routing strategies and failover

This page is the contract from ADR-007 (issue #134). It covers synthetic
router model IDs, built-in and custom strategies, the `strategy-tree.v1`
DSL, ranking explanations, benchmark data and the failover failure-class
contract.

## Routers

A router is a synthetic model ID that selects among listed member model
IDs. Routers cannot contain other routers.

```json
[
  {
    "id": "router/fast-and-cheap",
    "strategy": "cheap-smart",
    "members": ["openai/gpt-4o-mini", "anthropic/claude-3-5-haiku"],
    "aliases": ["fast-cheap"],
    "enabled": true,
    "listed": true,
    "description": "Cheap model scoring at least 70"
  }
]
```

Routers are configured through `ROUTERS_JSON`, through
`MODELS_JSON` entries with `"type": "router"` (or `"strategy"` +
`"members"`), or through the in-process control-plane helpers and minimal
admin endpoints below. A router may reference a built-in strategy name
(`ordered`, `cheapest`, `highest_quality`), a strategy ID from
`STRATEGIES_JSON`, or declare an inline strategy definition as
`"strategy": { ... }`.

- Members are resolved through the catalogue; aliases are accepted.
- Nested routers and router IDs under the reserved `og/` prefix are
  rejected.
- Requests to a router echo the router ID in responses while each upstream
  provider receives its member's upstream model name.
- Fallback walks ranked member/provider targets in rank order.
- If no member qualifies (for example all benchmark facts are missing or
  every member is filtered out), the router returns
  `404 model_not_found`.

### Built-in routers

Built-in routers live under the reserved `og/` prefix and rank across
connected catalogue models for the request dialect:

| Router | Strategy |
|---|---|
| `og/most-intelligent` | Highest benchmark `intelligence` score. |
| `og/cheapest` | Lowest catalogue `cost-per-task`. |
| `og/fastest` | Lowest benchmark `time-per-task`. |
| `og/cost-constrained` (alias `og/best-value`) | Filter `cost-per-task <= ROUTING_COST_CONSTRAINT` (default `0.01`), then highest `intelligence`. |
| `og/most-intelligent-cheap` (alias `og/best-value`) | Same as `og/cost-constrained`. |
| `og/fastest-cheap` | Filter `cost-per-task <= ROUTING_COST_CONSTRAINT`, then lowest `time-per-task`. |

Built-ins require configured benchmark data and an eligible connected
provider for a member. Missing benchmark facts exclude the member; when no
member qualifies the router stops answering with `404 model_not_found` and
is omitted from `/v1/models`. Built-ins can be hidden (`listed: false`) or
disabled (`enabled: false`) through `ROUTERS_JSON` or the update/state
helpers, but their strategy or members cannot be edited and they cannot be
deleted.

## Strategies

Built-in strategies:

- `ordered` — members in the configured order.
- `cheapest` — lowest catalogue `cost-per-task`.
- `highest_quality` — highest configured benchmark `intelligence`.

Custom strategies use the declarative `strategy-tree.v1` pipeline:

```json
{
  "id": "cheap-smart",
  "type": "custom",
  "schema": "strategy-tree.v1",
  "metric_versions": {
    "intelligence": "bench-v1",
    "time-per-task": "latency-v1"
  },
  "price": {"input_weight": 0.7, "output_weight": 0.3},
  "token_assumption": {"input_tokens": 1000, "output_tokens": 500},
  "pipeline": [
    {
      "filter": {
        "and": [
          {"fact": "intelligence", "op": ">=", "value": 70},
          {"fact": "price", "op": "<", "value": 0.01}
        ]
      }
    },
    {"filter": {"fact": "time-per-task", "op": "<=", "value": 500}},
    {
      "sort": [
        {"fact": "intelligence", "order": "desc"},
        {"fact": "cost-per-task", "order": "asc"}
      ]
    }
  ]
}
```

Schema rules:

- At most **8 pipeline steps**. Every step is either `filter` or `sort`.
- The final step must be a `sort` step taking **1–4 facts** with `asc` or
  `desc`. Only one sort step is allowed and it must be last.
- Facts: `intelligence`, `cost-per-task`, `time-per-task`, `price`
  (blended per-1k price using operator `input_weight`/`output_weight`;
  defaults are `0.5`/`0.5`).
- Filters support `>=`, `<=`, `>`, `<` and nested `and` groups over facts.
  `or` is not supported.
- `metric_versions` must declare a non-empty version for every
  benchmark-backed fact used by the pipeline (`intelligence`,
  `time-per-task`). `cost-per-task` is derived from catalogue rates using
  `token_assumption` unless a benchmark supplies an override. `price` is
  derived from catalogue rates.
- Strategies are content-addressed: validation computes a SHA-256 digest
  over the normalised definition. Explanations also emit an
  `evidence_digest` over the strategy digest, metric versions, ranked facts
  and excluded reasons.
- Invalid definitions raise `400 invalid_strategy` via validation, CRUD,
  config loading or router execution.

## Benchmark data and facts

`BENCHMARKS_JSON` is an array of benchmark entries:

```json
[
  {
    "model": "openai/gpt-4o-mini",
    "provider": "openai",
    "dialect": "openai",
    "intelligence": 82.5,
    "time_per_task": 1.2,
    "cost_per_task": 0.0007,
    "reasoning_effort": null,
    "metric_versions": {
      "intelligence": "bench-v1",
      "time-per-task": "latency-v1"
    },
    "source": "internal-eval",
    "updated_at": "2026-12-30"
  }
]
```

- `model` accepts a canonical ID or alias; `provider` and `dialect` are
  optional narrowing filters.
- `reasoning_effort` selects a variant when the request declares
  `reasoning_effort` (or `reasoning.effort`). If no exact variant exists,
  a non-variant entry is used; variant-specific data is never used for a
  request with a different effort.
- Missing benchmark or catalogue facts exclude the member with a reason
  and `value` in the explanation.

## Eligibility, capability and price intersection

Router, strategy, model, dialect, API-key allow-list and provider-access
filters all intersect before ranking:

- Members must be enabled, have a route for the request dialect, a
  configured provider credential, and at least one provider passing
  `x-og-provider` / `x-og-provider-order` and provider enable flags.
- Capability requirements are inferred from the request (streaming,
  tools, structured output, reasoning controls, images/files, web search)
  and checked against `opengateway.capabilities`. Ineligible members are
  excluded with a `capability_ineligible` reason before dispatch.
- Only eligible providers contribute to price/fact calculation. Blended
  `price` and derived `cost-per-task` require matching input and output
  rates on every eligible provider; a missing rate excludes the member
  with `price_unavailable`.
- API-key model allow-lists can name the router ID (allowing all members)
  or individual member model IDs/aliases (narrowing the eligible members).

## Explain endpoint

The explanation returns `router`, `dialect`, `strategy` (id, type,
schema, digest, metric versions), `strategy_digest`, `metric_versions`,
`evidence_digest`, `ranked`, and `excluded`.

Each ranked member includes its rank, model, representative provider,
`selected` flag, facts, per-fact metric versions, evidence (source/detail)
and ordered provider targets. Each excluded member includes `reasons`,
a summary `reason` string and the actual `value` (`actual` in the
convenience field) that caused exclusion.

Endpoints:

- `POST /admin/v1/routers/{router_id}/explain` (admin key) with an
  optional request body or `{"request": {...}}`.
- `GET /admin/v1/routers/{router_id}/explain` (admin key) for the default
  ranking.
- `POST /v1/routers/{router_id}/explain` for callers, applying the key's
  model allow-list.

Invalid strategies on the router return `400 invalid_strategy`. Unknown
routers return `404 model_not_found`.

## Config and control-plane helpers

Full control-plane persistence and roles are #138. Issue #134 provides
config loaders and in-process storage helpers in
`opengateway.routers`:

- `list_routers`, `get_router`, `create_router`, `update_router`,
  `delete_router`, `set_builtin_router_state`
- `list_strategies`, `get_strategy`, `create_strategy`,
  `update_strategy`, `delete_strategy`
- `clear_routing_state` (test helper)

Minimal FastAPI endpoints mirror these helpers under `/admin/v1/routers`
and `/admin/v1/strategies` (`GET` list, `POST` create, `GET`/`PUT`/`DELETE`
by ID), protected by the admin key. POST create returns `201`.

## Fallback failure classes

Fallback decisions are structured only; error message text is never
consulted. The only failure classes that trigger fallback are:

| Class | Sources |
|---|---|
| `rate-limited` | HTTP 429 or structured `rate_limit_exceeded` / `rate_limit_error`. |
| `timeout` | Transport timeout (`httpx.TimeoutException`/`TimeoutError`), HTTP 408/504, or structured timeout code/type. |
| `provider-unavailable` | HTTP 500/502/503/529, structured overloaded/unavailable code/type, or a **structured** provider 404 route/model error (`model_not_found`, `route_not_found`, `deployment_not_found`, `endpoint_not_found`, `model_unavailable`, `model_not_available`, `unknown_model`, or `not_found_error` with `param: "model"`). |
| `transport-error` | `httpx.ConnectError`, `ReadError`, `WriteError`, `RemoteProtocolError`, or `ConnectionError`. Client-side/post-response errors such as `CloseError`, `LocalProtocolError`, `DecodingError` and `UnsupportedProtocol` do not fall back. |
| `context-length-exceeded` | HTTP 400/413/422 with structured `context_length_exceeded`, `context_window_exceeded`, `prompt_too_long`, `context_too_long` or `input_too_long`. |

Other errors return to the client. In particular:

- An **unstructured** 404 (including one whose message says "model not
  found") does **not** fall back.
- Structured 404 private-model or provider-resource errors (`private_model`,
  `resource_not_found`, `model_access_denied`, permission/forbidden markers)
  do **not** fall back.
- Message text cannot make a non-class failure retryable or a transient
  status non-retryable; only exception type, HTTP status and structured
  error fields decide.

### Attempt limits

- `MAX_NATIVE_ATTEMPTS` / `x-og-max-attempts` sets the maximum native
  provider attempts per request, **1–16**. Default is `8`.
- `1` disables provider fallback entirely (only the first target is
  attempted).
- Out-of-range or malformed header values return `400 invalid_request`.
- Every provider call (including same-provider continuation retries) counts
  against the native attempt cap.

### Streaming

Fallback happens only before the first streamed output frame. Once any
frame has been sent to the client, a failure is surfaced in-stream as the
dialect error event; the gateway does not switch providers mid-flight.

### Continuations and prompt-cache affinity

A request is treated as a continuation when it contains an assistant
message, sets `previous_response_id`/`conversation_id`, or has
`"continuation": true`. Before moving to another target, a continuation
retries the same provider up to **3 times** (same member/upstream model, so
prompt-cache affinity is preserved). Non-continuation requests move to the
next target immediately after one failure.

### Context-window pre-filtering

Before dispatch, self-contained text requests (text-only messages, no
media/file parts, no stored-context fields) pre-filter router members
against known context windows using the gateway's prompt-token estimate:

- A member whose known window is smaller than the estimated prompt is
  excluded with `context_window_exceeded`.
- Requests with images/files/audio, malformed content parts, stored
  context (`previous_response_id`, `conversation_id`, `stored_context`,
  `file_id`) or unknown windows skip pre-filtering.
- A single-model route still reports context overflow through fidelity
  negotiation (`422 unsupported` / `context_window_exceeded`).

## Retry policy and provider health

Transient failures use a bounded retry policy instead of immediate hammering:

- Exponential backoff with 250 ms base, 8 s cap and ±25% jitter
  (`RETRY_BACKOFF_BASE_SECONDS`, `RETRY_BACKOFF_MAX_SECONDS`,
  `RETRY_JITTER_FRACTION`).
- Upstream `retry-after-ms`, `x-ms-retry-after-ms` and `Retry-After` (seconds
  or HTTP date) are honoured and clipped by a per-request retry time budget
  (`RETRY_TIME_BUDGET_SECONDS`, default 30 s). If a provider asks for longer
  than the remaining budget the retry is skipped and the attempt records the
  skipped hint and reason rather than sleeping past the caller's patience.
- Non-continuation requests only retry the final remaining target (default one
  attempt, `RETRY_SAME_TARGET_ATTEMPTS`), so provider fallback is not amplified
  by duplicate primary calls. Continuation requests retry the same provider up
  to 3 times for prompt-cache affinity with the same backoff policy.
- Streaming retries and fallbacks happen only before the first frame; a
  mid-stream failure is surfaced as an error frame and never triggers a retry.
- Attempt entries in traces expose `attempt`, `failure_class`,
  `retry_wait_ms`, `retry_wait_source`, `retry_after_seconds`,
  `retry_after_header`, `retry_skipped_ms`, `retry_skipped_reason`,
  `same_target_retry` and `health_state`.

Provider/deployment health is tracked in a shared process-wide circuit breaker
(`closed` → `open` → `half-open`). Failure attribution never inspects message
text: caller errors (400/404/422, policy and context-length errors) are
ignored, retryable credential failures cool key-pool entries rather than
opening a deployment breaker, and deployment failures (429, 5xx, timeouts and
transport errors) update a sliding window. The breaker opens on a failure-rate
threshold with a minimum sample volume (`HEALTH_FAILURE_RATE_THRESHOLD`,
`HEALTH_MIN_REQUESTS`, `HEALTH_WINDOW_SECONDS`) or on consecutive failures
(`HEALTH_CONSECUTIVE_FAILURE_THRESHOLD`), cools down for
`HEALTH_COOLDOWN_SECONDS` with exponential escalation capped by
`HEALTH_MAX_COOLDOWN_SECONDS`, admits one half-open probe, and closes on
success. An open sole target remains selectable as a last resort rather than
making a route permanently unavailable. `GET /admin/v1/provider-health` returns
the secret-free snapshot.
