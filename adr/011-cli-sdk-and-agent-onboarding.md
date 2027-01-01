# ADR-011: CLI, client SDKs and agent onboarding

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

Users interact with the gateway three ways: through their own code, through
a terminal/CI script, and increasingly through coding agents. Today
OpenGateway has no official SDK or CLI, so the only interface is raw HTTP.

Coding agents also create a trust problem: giving an agent a master key or
provider keys to set up the gateway exposes credentials to the agent process.
Scripts need stable machine-readable output and secret-safe defaults.

## Decision

1. **Ship an `og` CLI** that calls the control-plane API and prints a
   versioned JSON envelope (`schemaVersion`, `command`, `data`, pagination
   cursors, documented exit codes) for every command.
2. **Command groups** cover keys, budgets, alerts, workspaces/users/invites,
   providers, models/routers/strategies, pricing, limits, observability,
   audit, spend/usage, auth and doctor. `og api` can call any management
   endpoint with fail-closed secret masking.
3. **Device-style browser login:** CLI prints a short code and URL, the user
   approves in the browser, and the CLI stores a personal token in a
   user-only profile; env token supported for one-off runs. HTTPS required
   except loopback.
4. **Agent onboarding:** `og guide` and `og schema` let an agent discover the
   workflow and command schema. During setup the user — not the agent — reads
   the master key and approves the agent in the browser, so the agent never
   sees the master key or provider keys.
5. **Client SDKs for TypeScript, Python and Rust:**
   - `Router` layer: one model ID across dialects, direct-provider mode or
     gateway mode by changing constructor options.
   - `core` router: user-defined ordered routes, provider clients (OpenAI,
     Anthropic, Google, OpenAI-compatible, local), hooks/observers and sinks.
   - Streaming, structured output with typed parsing, tool loops,
     conversations, batch jobs, model listing, gateway limits/headers and
     typed errors.
   - Retry policy: configurable attempts with exponential backoff, jitter and
     Retry-After handling; streams get one attempt per route.
   - Capability declarations prevent dispatching unsupported requests;
     observers log metadata without prompt text; an
     `AllRoutesFailedError` carries per-attempt failures.
6. **Version alignment:** CLI/SDK releases track the gateway's API version
   and are published from CI.

## Consequences

### Positive

- Scripts and agents get deterministic, parseable output and safe secret
  handling.
- Application code can switch from direct providers to the gateway without
  rewriting calls.
- Agent onboarding avoids credential exposure.

### Negative / trade-offs

- Three SDKs are a long-term maintenance commitment with language-specific
  packaging/testing.
- CLI command surface must stay in sync with control-plane API.
- Masking/projection logic is subtle and must fail closed.

### Follow-ups

- Issues #144 (CLI/agent onboarding) and #145 (SDKs).
- Generate command docs/schema from a single definition.
- Publish packages from release-please workflow.

## References

- ADR-005: Stable error-code taxonomy and retry contract
- ADR-009: Workspaces, roles and control plane
- `docs/roadmap.md` — Phase 4: Distribution and operations
