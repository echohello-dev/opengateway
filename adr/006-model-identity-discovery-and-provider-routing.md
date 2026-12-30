# ADR-006: Model identity, discovery and provider routing order

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway routes by matching a model string in the request body to a
`ROUTES_JSON` rule (primary provider + optional fallback) or a prefix rule
(`gpt-*`, `claude-*`, etc.). There is no namespaced model identity, no
`GET /v1/models`, and no way for a caller to know which models/dialects their
key can use or which providers serve a model.

When a logical model is available from several providers and on several
client dialects, callers need predictable selection order and operators need
per-route overrides without breaking existing traffic.

## Decision

1. **Canonical model IDs use `<provider>/<model>`** (for example
   `openai/gpt-4o-mini`, `anthropic/claude-3-5-sonnet`). Responses echo the
   model ID the caller sent. Legacy un-namespaced names remain accepted and
   resolved through existing `ROUTES_JSON`/prefix rules for compatibility.
2. **A logical model maps to per-dialect routes**, each with an ordered list
   of eligible providers and capability metadata from ADR-004.
3. **Default provider order** for a route: cheapest catalogue list price,
   then first-party provider, then provider ID. Providers retiring within 14
   days sort last. Operators may override the order per route and reset it to
   default.
4. **Request-level provider control:** `x-og-provider` (comma-separated
   allow-list) and `x-og-provider-order` (comma-separated preference order).
   Malformed values or unknown provider IDs return `400`; when no allowed
   provider can serve the model return `422 provider_not_served` with the
   providers that can.
5. **Discovery endpoint:** `GET /v1/models` lists models the calling key can
   call, once per serving dialect, with dialect, provider order/eligibility,
   context and pricing metadata. A Gemini-shaped listing is returned when the
   request authenticates with `x-goog-api-key`. Single-model lookup returns
   route and provider metadata.
6. **Per-model flags:** `enabled` (accept requests) and `listed` (appears in
   `/v1/models`). A hidden model still serves existing callers.
7. **Workspace availability states:** `available`, `restricted`,
   `not_listed`, `provider_off`, `needs_provider_key`, `workspace_paused`.
8. **Custom models and aliases:** an operator may map an ID to a custom
   model server, test it before enabling, restrict which keys can call it,
   and expose an existing model under a chosen ID. Custom routes carry an
   `unreviewed` trust marker in responses.

## Consequences

### Positive

- Model IDs are unambiguous across providers and dialects.
- Discovery lets SDKs, agents and dashboards agree on what is callable.
- Per-route provider order and per-request narrowing support cost/latency
  tuning without code changes.

### Negative / trade-offs

- Duplicate IDs or aliases need conflict validation.
- Prefix routing and exact rules coexist with new IDs; migration guidance is
  needed.
- Price-based default ordering depends on catalogue freshness.

### Follow-ups

- Issues #132 (discovery/availability) and #133 (IDs/provider order).
- Add catalogue pricing metadata and retiring-provider data inputs.
- Extend control-plane API with model/provider access policy.

## References

- ADR-004: Multi-dialect client API surface and fidelity policy
- ADR-007: Declarative routing strategies and failover
- ADR-009: Workspaces, roles and control plane
- `docs/roadmap.md` — Phase 0: Protocol foundations
