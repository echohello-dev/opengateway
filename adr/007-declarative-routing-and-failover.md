# ADR-007: Declarative routing strategies and failover classes

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

Today routing is a per-model primary provider plus optional single fallback,
or a prefix rule. Teams want to expose a stable model ID that chooses among
several models under quality/cost/latency constraints, and falls back only
when the failure is one where another model can realistically help. Blind
retries or fallback on every error multiply spend and latency.

Operators also need to understand why a router picked a model, and callers
need evidence of which strategy and data were used.

## Decision

1. **Routers are synthetic model IDs** that select among listed member
   models; routers cannot contain other routers.
2. **Built-in strategies:**
   - `ordered` — first member, then the next on fallback
   - `cheapest` — lowest catalogue price
   - `highest_quality` — highest configured benchmark score
   - `custom` — declarative pipeline over facts
3. **Custom strategy schema (`strategy-tree.v1`):**
   - up to 8 pipeline steps
   - facts: `intelligence`, `cost-per-task`, `time-per-task`, and blended
     `price` (operator input/output weights)
   - filters support `>=`, `<=`, `>`, `<` and `and`
   - final `sort` takes 1–4 facts, `asc` or `desc`
   - declare metric versions for benchmark-backed facts; strategies are
     content-addressed and emit an evidence digest
   - preview/explain endpoint returns ranked members, excluded members,
     reason and actual value; unsupported strategies return
     `400 invalid_strategy`
4. **Built-in routers** live under a reserved prefix (e.g. `og/`):
   quality-first, cheapest, fastest, cost-constrained variants. They use
   configured benchmark data across connected providers per dialect, respect
   reasoning-effort variants, and may be hidden/disabled but not edited.
   Missing benchmark facts exclude a member; if no member qualifies the
   router stops answering with `404 model_not_found`.
5. **Fallback failure classes:** `rate-limited`, `timeout`,
   `provider-unavailable`, `transport-error`, `context-length-exceeded`.
   Any other error returns to the client. Message text alone never decides
   fallback.
6. **Rules:**
   - max native attempts per request, 1–16 (1 disables fallback)
   - fallback only before the first streamed output
   - provider 404 is provider-unavailable only when it is a structured
     route/model error; private models and provider resources never fall back
   - continuations retry the same provider up to 3 times (prompt-cache
     affinity) before moving on
   - self-contained text requests pre-filter by context window; media,
     stored context and unknown windows skip pre-filtering
7. **Eligibility intersection:** router, strategy, model, dialect and
   API-key/provider-access filters all apply; only eligible providers
   contribute to price. Blended price strategies require matching input and
   output rates across eligible providers.
8. **Persistence/API:** routers and strategies are managed through the
   control plane and CLI; dashboard can select/hide but not edit custom
   strategies.

## Consequences

### Positive

- Operators can express "cheapest model scoring ≥ X" without code changes.
- Explain responses make rankings auditable and testable.
- Scoped fallback avoids surprise cross-model retries and spend.

### Negative / trade-offs

- Strategy DSL and benchmark-metric versioning add schema maintenance.
- Built-in routers depend on fresh benchmark/catalogue data; stale data
  changes rankings.
- Attempt caps and pre-filtering add request-path complexity.

### Follow-ups

- Issue #134: strategies, routers, explain endpoint, failover rules.
- Define benchmark data adapters/refresh pipeline.
- Add tests for mixed-capability members and missing metrics.

## References

- ADR-006: Model identity, discovery and provider routing order
- ADR-008: Budgets, limits and cost-governance semantics
- `docs/roadmap.md` — Phase 1: Routing and cost control
