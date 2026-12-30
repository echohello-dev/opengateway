# Budgets, limits and cost governance

OpenGateway supports budgets at six scopes with UTC time windows, hard
refusals or alert-only warnings, a limits endpoint and success headers.
See ADR-008 for the decision record and [docs/alerts.md](alerts.md) for
threshold alerts, inbox and delivery channels.

## Budget scopes

| Scope | `target` | Applies to |
|---|---|---|
| `key` | key id or `*` | One virtual key, or every key (default). |
| `person` | person/user id or `*` | All workspaces, or narrow with `workspace_id`. |
| `model` | model id or `*` | One requested model, or every model. |
| `workspace` | workspace id | Every key in that workspace. |
| `organisation` | organisation id | Every key in that organisation. |
| `group` | identity group or `*` | Keys carrying that group; `*` is a group default. |

Per-key defaults for a workspace or organisation use `scope: key`,
`target: "*"` and the `workspace_id` / `org_id` qualifier. Group defaults
use `scope: group, target: "*"`. Aliases `key_default`, `group_default`
and `organization` are accepted. The tightest applicable budget wins.

## Windows and settled spend

| Window | Starts | Resets (`resets_at`) |
|---|---|---|
| `day` | 00:00 UTC | Next 00:00 UTC |
| `week` | Monday 00:00 UTC | Next Monday 00:00 UTC |
| `month` | 1st 00:00 UTC | 1st of next month 00:00 UTC |
| `total` | Budget creation | Never (`resets_at: null`) |

Cost counts in the UTC window in which the request was **accepted**, not
when it settled. A request that straddles midnight counts in the old day.
`total` counts from budget creation.

### Overrun semantics (settled spend)

The pre-dispatch check reads settled spend from the ledger. It does not
reserve estimated cost for hidden-scope budgets. Concurrent requests and
multiple replicas can therefore overshoot a limit before earlier requests
finish and settle:

- With `N` concurrent requests, overshoot can be up to roughly `N ×
  worst-case request cost` on top of the remaining budget.
- Replicas do not share in-process concurrency slots; the spend ledger is
  shared, but settlement is not atomic with dispatch.
- For small budgets, lower `BUDGET_KEY_CONCURRENCY` /
  `BUDGET_SCOPE_CONCURRENCY` and set a conservative `max_tokens` so the
  worst-case gap is bounded. Use `reserve`-style headroom (for example a
  90% soft threshold) if you must avoid crossing a hard external cap.

Key and person budgets additionally refuse when the worst-case cost of the
requested output (at the cheapest eligible provider price) exceeds the
remaining amount. Alert-only budgets do not refuse and do not surface in
headers.

## Modes and unknown prices

- `on_limit: refuse` (default) refuses with `402 budget_exceeded` and
  `x-should-retry: false`.
- `on_limit: alert` never refuses and never appears in budget headers.
- `unknown_price`: `deny` (default) returns `403 price_unavailable` before
  dispatch when a refusing budget applies and the model has no known price;
  `allow` permits the call and records unpriced spend (`priced: false`,
  cost 0). Reprice later through `POST /admin/v1/spend/reprice`; retroactive
  cost keeps the original `occurred_at`, so it counts in the period the
  request was made in.

## Refusal contract

`402 budget_exceeded` carries an `error.limit` object:

```json
{
  "error": {
    "message": "budget exceeded",
    "type": "insufficient_quota",
    "param": null,
    "code": "budget_exceeded",
    "limit": {
      "scope": "key",
      "window": "month",
      "resets_at": "2027-01-01T00:00:00.000000Z",
      "limit_usd": 50.0,
      "spent_usd": 50.0
    }
  }
}
```

`limit_usd` and `spent_usd` appear only for key and person budgets. For
workspace, organisation, model and group budgets the refusal contains only
`scope`, `window` and `resets_at`; amounts are never leaked in errors or
headers. `403 price_unavailable` also carries `x-should-retry: false`.

## Success headers

Successful responses emit the tightest **visible refusing** budget
(key or person only):

| Header | Example |
|---|---|
| `x-og-budget-remaining-usd` | `12.500000` |
| `x-og-budget-limit-usd` | `20.000000` |
| `x-og-budget-scope` | `key` or `person` |
| `x-og-budget-window` | `day`, `week`, `month` or `total` |
| `x-og-budget-reset` | ISO-8601 UTC reset, or `never` for `total` |

Alert-only, workspace, organisation, model and group budgets never appear
in these headers.

## `GET /v1/limits`

Authenticated with a normal bearer key, returns every budget and rate
limit reaching that key:

```json
{
  "key_id": "vk_123",
  "budgets": [
    {
      "id": "bgt_abc",
      "scope": "key",
      "window": "month",
      "mode": "refuse",
      "unknown_price": "deny",
      "thresholds": [50.0, 80.0, 100.0],
      "limit_usd": 50.0,
      "spent_usd": 12.5,
      "remaining_usd": 37.5,
      "resets_at": "2027-01-01T00:00:00.000000Z",
      "visible": true
    }
  ],
  "rate_limits": [
    {"kind": "rpm", "limit": 60, "window": "minute"},
    {"kind": "concurrency", "scope": "key", "limit": 32}
  ],
  "rpm_limit": 60,
  "tpm_limit": null
}
```

Hidden-scope budgets are listed by scope/window/mode/reset only and omit
`limit_usd`, `spent_usd` and `remaining_usd`. Legacy `max_budget` appears
as a token budget entry (`limit_tokens` / `spent_tokens`).

## Concurrency caps

While any budget applies, concurrent requests are capped per key (default
32, `BUDGET_KEY_CONCURRENCY`) and per other applicable scope (default 256,
`BUDGET_SCOPE_CONCURRENCY`). Over-limit returns `429 rate_limited` with
`retry-after: 1`, `x-og-limit-scope: <scope>`, `x-og-limit-kind:
concurrency` and `error.limit: {"scope": "<scope>", "window":
"concurrency"}`.

## Legacy compatibility

Existing virtual-key columns still work and are preserved:

- `max_budget` / `budget_used` remain a cumulative token budget on the key,
  refusing with `402 budget_exceeded`.
- `max_cost_usd` is treated as a visible key `total` budget for the
  pre-dispatch worst-case estimate, with the legacy error message
  (`cost budget exceeded ... max_cost_usd`). When the route has no price
  it keeps the legacy skip behaviour instead of returning
  `price_unavailable`. New multi-scope budgets should be used for new
  deployments.
- `rpm_limit` keeps the per-key RPM limiter and appears in `/v1/limits`.

## Multi-dialect routes

Budget evaluation, concurrency caps, success headers, refusal envelopes
and spend settlement apply to every dialect route (`/v1/chat/completions`,
OpenAI Responses `/v1/responses`, Anthropic `/v1/messages` and Gemini
`/v1/models/{model}:generateContent`). Refusals use the dialect's native
error envelope and carry the same `limit` metadata (amounts only for
visible key/person scopes); `countTokens` endpoints do not charge spend
or refuse on budget.

## Control-plane integration

Control-plane inference keys (`#138`) carry `workspace_id`, owning
`user_id` (personal keys), organisation id, groups and role into budget
context, so `workspace`, `person`, `organisation` and `key` budgets reach
those keys directly. Workspace policy `max_budget` / `max_cost_usd` /
`rpm_limit` / `tpm_limit` remains the compatibility ceiling alongside
multi-scope budgets.

Admin endpoints use the control-plane scope model: budget/channel reads
require `policies:read`, budget/channel mutations require
`policies:write`, spend/alert-inbox reads require `usage:read`, and
delivery processing requires `policies:write`. Root and legacy admin keys
keep full access. A workspace-scoped admin key or session is clamped to
its workspace: budget lists, spend reports, alert inbox and delivery
history are filtered, and budget/channel creation defaults to that
workspace. Mutations record audit events (`#142`).

## Minimal admin endpoints

Admin/root key or scoped admin credential required (`/admin/v1/...`):

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/admin/v1/budgets` | List all budgets with amounts. |
| `POST` | `/admin/v1/budgets` | Create a budget (`scope`, `target`, `limit_usd`, `window`, `on_limit`, `unknown_price`, `thresholds`, qualifiers). |
| `GET/PATCH/DELETE` | `/admin/v1/budgets/{id}` | Inspect, update limit/mode/thresholds/window or delete. |
| `GET` | `/admin/v1/spend` | Spend/usage ledger report with filters and totals. |
| `POST` | `/admin/v1/spend/reprice` | Retroactively price unpriced model ledger entries. |

Example:

```bash
curl -X POST http://localhost:8080/admin/v1/budgets \
  -H "Authorization: Bearer $ROOT_KEY" \
  -H 'content-type: application/json' \
  -d '{"scope":"workspace","target":"ws-1","limit_usd":500,"window":"month","on_limit":"refuse"}'
```

Storage uses embedded SQLite (`.opengateway/budgets.sqlite3`,
`BUDGET_DB_PATH`) by default, or Postgres when `DATABASE_URL` is set.
Set `BUDGET_STORE=sqlite|postgres` to override.
