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
   before the provider call. For a key or person budget whose amounts the
   caller may see, also check the worst-case cost of the requested maximum
   output at the cheapest eligible price; refuse if it exceeds the
   remaining amount.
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
9. **Concurrency caps:** while a budget applies, cap concurrent requests per
   key and per other applicable scope (configurable; defaults 32 per key,
   256 per other scope); over-limit returns `429` with `retry-after: 1` and
   scope metadata.
10. **Honest overrun documentation:** settled spend is checked before each
    request; concurrent requests and replicas can overshoot. Document
    guidance (lower concurrency/output limits for small budgets).
11. **Alerts:** spend thresholds (configurable percentages) raise one alert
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

- More tables/scopes and background alert evaluation.
- Worst-case prechecks can refuse requests that would have cost less than
  estimated; that bias is intentional for caps.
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
