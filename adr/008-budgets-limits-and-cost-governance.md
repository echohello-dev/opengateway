# ADR-008: Budgets, limits and cost-governance semantics

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway has per-key cost controls: a token budget (`max_budget`), a USD
estimate cap (`max_cost_usd`) and an RPM limit backed by Redis. Teams need
budgets by key, person, model, workspace and organisation, across time
windows, with a choice between refusing traffic and alerting only. Callers
need a predictable refusal contract and visibility into what remains before
they are refused.

Settled-spend checks also have unavoidable overrun characteristics under
concurrency and multi-replica deployments; silently pretending budgets are
exact would mislead operators.

## Decision

1. **Budget scopes:** key, person (all workspaces or one), model (all or
   one), workspace, organisation, per-key defaults for workspace/org, and
   identity-provider group defaults. The tightest applicable budget wins.
2. **Windows:** `day`, `week`, `month`, `total`. Day resets at 00:00 UTC,
   week on Monday 00:00 UTC, month on the 1st 00:00 UTC; `total` never resets
   and counts from creation. Costs count in the UTC period when the request
   was accepted.
3. **Modes:** `on_limit: refuse` (default) or `alert`. Alert-only budgets
   never refuse and never appear in response headers.
4. **Pre-dispatch checks:** every applicable refusing budget is checked
   before the provider call. For every refusing scope (including hidden
   workspace/org/model/group budgets, whose refusal payloads omit amounts),
   compute the worst-case cost of prompt tokens including tools/system
   plus requested maximum output tokens at the selected route's price, and
   refuse if it exceeds the remaining amount. Atomically reserve that
   estimate in the shared ledger (SQLite transaction / Postgres
   transaction with advisory locks) so concurrent requests and replicas
   cannot oversubscribe remaining headroom; settlement releases the
   reservation. Reservations carry a TTL so crash-orphaned slots expire.
   Reject requests above `MAX_REQUEST_OUTPUT_TOKENS`.
5. **Unknown prices:** a model or hosted tool with no known price returns
   `403 price_unavailable` before dispatch when a refusing budget applies,
   unless the budget sets `unknown_price: allow`. Calls made under an
   allowing budget can be priced retroactively; retroactive cost counts in
   the period they were made in.
6. **Refusal contract:** `402 budget_exceeded` with `x-should-retry: false`
   and a `limit` object `{scope, window, resets_at}`; include `limit_usd` and
   `spent_usd` only for budgets the caller may see (key/person), never for
   workspace/org/model budgets.
7. **Success headers:** emit the tightest key/person budget as
   `x-og-budget-remaining-usd`, `-limit-usd`, `-scope`, `-window`, `-reset`.
   Alert-only, workspace, org and model budgets are not exposed here.
8. **Limits endpoint:** `GET /v1/limits` returns every budget and rate limit
   reaching the calling key, with disclosed amounts only where permitted.
9. **Concurrency caps and rate limits:** while a budget applies, cap
   concurrent requests per key and per other applicable scope
   (configurable; defaults 32 per key, 256 per other scope); over-limit
   returns `429` with `retry-after: 1` and scope metadata. Enforce both
   RPM and TPM per-key limits with the distributed sliding-window limiter
   (TPM charges conservative prompt+max-output tokens at admission).
10. **Honest overrun documentation and fail-closed ledger:** pre-dispatch
    checks fail closed with `503 limits_unavailable` when the shared ledger
    is unreachable. Failed post-response settlements are appended to a
    durable local spool and replayed idempotently; `/v1/limits` and
    observability status expose ledger degradation. Remaining overrun
    surface is limited to expired/abandoned reservations until TTL and
    estimation error in streamed usage; document these bounds.
11. **Streaming settlement:** a client disconnect or missing terminal usage
    frame still settles accounting using the last observed usage or a
    conservative estimate from prompt plus streamed deltas, marking records
    `cancelled`/`estimated` while keeping the trace outcome `cancelled`.
12. **Alerts:** spend thresholds (configurable percentages) raise one alert
    per threshold per period, grouping crossings; raised limits alert only
    beyond previously reported values. Check periodically; retain alerts and
    deliver by email (SMTP) and Slack (webhook/app) with retry, delivery log,
    visibility filtering and test-send limits.

## Consequences

### Positive

- One budget model covers individual, team and organisation governance.
- Refusals are machine-readable and don't leak restricted amounts.
- Operators get early warning before hard stops.

### Negative / trade-offs

- More tables/scopes, reservation rows and background alert evaluation.
- Worst-case prechecks and reservations can refuse or queue requests that
  would have cost less than estimated; that bias is intentional for caps.
- Postgres reservation transactions take per-budget advisory locks, and
  SQLite reservations serialize on the database write lock.
- Ledger outages refuse new budgeted traffic and temporarily spool failed
  settlements locally until replay.
- Alert delivery introduces SMTP/Slack configuration and retry state.

### Follow-ups

- Issues #135 (budgets/limits) and #136 (alerts/delivery).
- Migrate existing key columns (`max_budget`, `max_cost_usd`, `rpm_limit`)
  into the new model while preserving compatibility.
- Add spend/usage report views over the same cost ledger.

## References

- ADR-005: Stable error-code taxonomy and retry contract
- ADR-009: Workspaces, roles and control plane
- `docs/roadmap.md` — Phase 1: Routing and cost control
