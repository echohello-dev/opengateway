# ADR-005: Stable error-code taxonomy and retry contract

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway error responses currently expose a status and a small type
(`invalid_request_error`, `rate_limit_error`, `permission_error`,
`configuration_error`, etc.). Different causes share the same status, so
clients cannot tell a missing model from an invalid request, or a spent
budget from a rate limit, without parsing message text. OpenAI and Anthropic
SDKs also auto-retry several statuses unless the gateway tells them not to.

As we add more dialects, budgets, failover and streaming, the retry contract
must be precise and testable.

## Decision

1. **Every gateway failure carries a stable `error.code`** (snake_case) in the
   dialect's native envelope. Document the complete code table and map each
   code to an HTTP status per dialect.
2. **Clients branch on `error.code`, not HTTP status.** Status remains for
   transport/SDK compatibility.
3. **Classify retryability explicitly:**
   - Retryable: `rate_limited` (429), `provider_unavailable` (503),
     `invalid_upstream_response` (502), `provider_timeout` (504),
     `limits_unavailable` / `continuation_unavailable` (503).
   - Non-retryable: `budget_exceeded` (402), `price_unavailable` (403),
     `permission_denied` (403), `model_not_found` (404), `invalid_request`,
     `invalid_json`, `unsupported` (400/422), `provider_not_served` (422),
     `review_required` (409), configuration errors (503).
4. **Emit retry guidance:** `retry-after` and `retry-after-ms` on `429`;
   `x-should-retry: false` on quota/price refusals (`402`,
   `403 price_unavailable`) so vendor SDKs do not loop.
5. **Standardise request IDs** on every response, including errors and
   streams: `x-request-id`, `request-id` and `x-og-request-id` carry the same
   value. Existing inbound echo behaviour is preserved for compatibility
   until v1, with a gateway-issued ID always available.
6. **Dialect-native streaming errors:** errors inside an already-started
   stream use the dialect's error event and preserve text already sent.
7. **Auth before body parsing:** missing/unknown/revoked keys get `401`
   `invalid_api_key`; disabled/expired/suspended keys get `403` with distinct
   codes. Provider keys are never forwarded to clients.

## Consequences

### Positive

- Clients, CLIs and agents can make correct retry decisions.
- Tests can assert codes rather than fragile message strings.
- SDK auto-retry loops stop on spent budgets and missing prices.

### Negative / trade-offs

- Existing responses gain a `code` field; callers that match on type/status
  still work, but docs must call out the new field.
- Dialect-native envelopes differ in shape; client code should read the
  normalised SDK error type.

### Follow-ups

- Issue #127: implement the taxonomy, headers and tests.
- Publish the code table in `docs/` and generate SDK error maps from it.
- Add contract tests that run against both the FastAPI and Mojo paths.

## References

- ADR-004: Multi-dialect client API surface and fidelity policy
- ADR-008: Budgets, limits and cost-governance semantics
- `docs/roadmap.md` — Phase 0: Protocol foundations
