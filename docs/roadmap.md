# OpenGateway Roadmap

This roadmap turns the clean-room research into an ordered delivery plan.
It keeps OpenGateway's core promises intact: MIT-licensed, every feature in
the open-source build, Mojo/flare as the default production server with the
FastAPI dev path, and no feature paywalls.

The plan is organised in five phases. Each phase has architecture decisions
(ADRs), concrete GitHub issues, and exit criteria. Phases can overlap where
dependencies allow, but protocol foundations come first so later features
share one contract.

## Guiding decisions

| ADR | Decision |
|---|---|
| [ADR-004](../adr/004-multi-dialect-api-and-fidelity.md) | Serve OpenAI Chat Completions, OpenAI Responses, Anthropic Messages and Gemini GenerateContent over one catalogue, with strict/best-effort fidelity negotiation |
| [ADR-005](../adr/005-error-taxonomy-and-retry-contract.md) | Stable `error.code` taxonomy, per-dialect envelopes, retry guidance headers, request-ID standard |
| [ADR-006](../adr/006-model-identity-discovery-and-provider-routing.md) | `<provider>/<model>` IDs, `/v1/models` discovery, per-dialect provider routes and ordering |
| [ADR-007](../adr/007-declarative-routing-and-failover.md) | Router model IDs, built-in and custom declarative strategies, scoped fallback failure classes |
| [ADR-008](../adr/008-budgets-limits-and-cost-governance.md) | Multi-scope budgets, UTC windows, refuse/alert modes, limits endpoint, budget headers, alerts |
| [ADR-009](../adr/009-workspaces-roles-and-control-plane.md) | Control-plane API, workspaces/roles/keys lifecycle, review-before-apply, OIDC/SCIM, workload identity |
| [ADR-010](../adr/010-privacy-first-observability.md) | Metadata-by-default traces, text opt-in, retention, OpenTelemetry export/ingest, audit log |
| [ADR-011](../adr/011-cli-sdk-and-agent-onboarding.md) | `og` CLI, versioned JSON output, browser-approved agent onboarding, TS/Python/Rust SDKs |
| [ADR-012](../adr/012-production-deployment-and-secret-custody.md) | Hardened Helm chart, secret custody/KMS, provider credentials/key pools, backup and migration safety |

---

## Phase 0 — Protocol foundations (target: v0.2)

**Goal:** define the wire contract that every later feature depends on.

| Issue | Title | ADR |
|---|---|---|
| [#127](https://github.com/echohello-dev/opengateway/issues/127) | Define stable error-code taxonomy and retry contract | ADR-005 |
| [#128](https://github.com/echohello-dev/opengateway/issues/128) | Implement OpenAI Responses API dialect | ADR-004 |
| [#129](https://github.com/echohello-dev/opengateway/issues/129) | Implement native Anthropic Messages API dialect | ADR-004 |
| [#130](https://github.com/echohello-dev/opengateway/issues/130) | Implement Gemini GenerateContent dialect | ADR-004 |
| [#131](https://github.com/echohello-dev/opengateway/issues/131) | Implement fidelity negotiation and degradation reporting | ADR-004 |
| [#132](https://github.com/echohello-dev/opengateway/issues/132) | Add model discovery endpoints and availability states | ADR-006 |
| [#133](https://github.com/echohello-dev/opengateway/issues/133) | Adopt provider/model IDs and provider routing order | ADR-006 |

**Exit criteria**

- OpenAI, Anthropic and Gemini SDKs can call their native dialects through
  both servers against the mock upstream.
- Every error carries a documented code; retry guidance headers are tested.
- `/v1/models` reflects the calling key's access and per-dialect routes.
- Existing Chat Completions callers continue to work.

---

## Phase 1 — Routing and cost control (target: v0.3)

**Goal:** make routing explainable and spend governable.

| Issue | Title | ADR |
|---|---|---|
| [#134](https://github.com/echohello-dev/opengateway/issues/134) | Implement declarative routing strategies and failover classes | ADR-007 |
| [#135](https://github.com/echohello-dev/opengateway/issues/135) | Add multi-scope budgets, limits endpoint and budget headers | ADR-008 |
| [#136](https://github.com/echohello-dev/opengateway/issues/136) | Add budget alerts and delivery channels | ADR-008 |
| [#137](https://github.com/echohello-dev/opengateway/issues/137) | Add provider credential store with encryption and key pools | ADR-012 |

**Exit criteria**

- A router ID can be configured with ordered, cost, quality or custom
  pipeline selection and returns rank explanations.
- Fallback follows the documented failure-class matrix and attempt caps.
- Budgets work across scopes/windows with refusal semantics, headers,
  `/v1/limits` and testable alert delivery.
- Provider credentials can be stored encrypted and rotated without restart.

---

## Phase 2 — Governance and control plane (target: v0.4)

**Goal:** let teams manage access and spend through an API and dashboard.

| Issue | Title | ADR |
|---|---|---|
| [#138](https://github.com/echohello-dev/opengateway/issues/138) | Add control-plane API for keys, workspaces and roles | ADR-009 |
| [#139](https://github.com/echohello-dev/opengateway/issues/139) | Add review-before-apply workflow for access-reducing changes | ADR-009 |
| [#140](https://github.com/echohello-dev/opengateway/issues/140) | Add OIDC SSO, SCIM provisioning and workload identity | ADR-009 |
| [#143](https://github.com/echohello-dev/opengateway/issues/143) | Add web dashboard for keys, spend, traces and routing | ADR-009 |

**Exit criteria**

- Workspaces, roles, key lifecycle and model/provider policy are enforced
  server-side and covered by authz tests.
- Access-reducing changes require a review digest acknowledgement.
- OIDC login, group mapping and SCIM provisioning work against local stubs.
- Dashboard covers connect-provider → create-key → first request → trace.

---

## Phase 3 — Observability (target: v0.5)

**Goal:** make request behaviour debuggable without leaking content by default.

| Issue | Title | ADR |
|---|---|---|
| [#141](https://github.com/echohello-dev/opengateway/issues/141) | Add request trace store with privacy-first capture and retention | ADR-010 |
| [#142](https://github.com/echohello-dev/opengateway/issues/142) | Add OpenTelemetry export, ingest and audit log | ADR-010 |

**Exit criteria**

- Traces record metadata by default; text capture requires env + request
  opt-in; retention sweeps enforce limits.
- OTLP export emits per-attempt GenAI spans without blocking requests.
- Audit log records every control-plane mutation and auth attempt.
- Recording failures never fail model requests.

---

## Phase 4 — Distribution and operations (target: v0.6 → v1.0)

**Goal:** make OpenGateway easy to adopt from code, CLI, agents and
production Kubernetes.

| Issue | Title | ADR |
|---|---|---|
| [#144](https://github.com/echohello-dev/opengateway/issues/144) | Add og CLI with JSON output, device login and agent onboarding | ADR-011 |
| [#145](https://github.com/echohello-dev/opengateway/issues/145) | Ship TypeScript, Python and Rust client SDKs | ADR-011 |
| [#146](https://github.com/echohello-dev/opengateway/issues/146) | Add Helm chart, secret custody and migration safety | ADR-012 |

**Exit criteria**

- CLI JSON envelopes, exit codes, masking and agent login flow are stable
  and documented.
- SDKs support unary, streaming, tools, structured output, retries and
  gateway mode across the three languages.
- Helm chart deploys hardened local cluster, passes `helm test`, and backup
  restore rehearsal succeeds for file and KMS KEK paths.

---

## Sequencing and dependencies

```mermaid
flowchart LR
    A["Phase 0<br/>Protocol foundations"] --> B["Phase 1<br/>Routing & cost"]
    A --> C["Phase 2<br/>Governance"]
    B --> C
    A --> D["Phase 3<br/>Observability"]
    C --> D
    C --> E["Phase 4<br/>Distribution & ops"]
    D --> E
```

- Error taxonomy (#127) should land before dialect work so new endpoints
  share envelopes from day one.
- Fidelity negotiation (#131) and capability metadata unblock router
  eligibility (#134).
- Control-plane API (#138) is the backend for dashboard (#143), CLI (#144)
  and review workflow (#139).
- Credential store (#137) and observability (#141/#142) feed the Helm and
  backup work (#146).

## Definition of done for every issue

- Tests cover both FastAPI and Mojo paths where the feature touches HTTP.
- `docs/` is updated alongside code (contract, config or operation).
- Errors follow ADR-005 and include a documented code.
- Metrics/observability hooks exist for new request-path behaviour.
- Changes respect the existing `sk-og-` key format (ADR-001) and dual-server
  architecture (ADR-002/ADR-003).
