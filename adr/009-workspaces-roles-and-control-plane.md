# ADR-009: Workspaces, roles, control plane and review workflow

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway is configured mostly through environment variables and keeps
virtual keys in a single Postgres table. Teams need separate workspaces,
people with roles, API key lifecycle, model/provider access policy,
invitations, SSO/SCIM and an auditable management API. Sensitive changes
that remove access should be reviewable before they break callers.

## Decision

1. **Control-plane HTTP API** under a versioned prefix (e.g. `/admin/v1/...`)
   separate from model invocation routes, with its own auth model:
   - dashboard sessions (browser sign-in)
   - admin keys with least-privilege presets (`admin`, `operator`,
     `viewer`, `finance`, `credential-admin`, `workspace-admin`)
   - inference keys (`sk-og-...`) never accepted on management routes
2. **Roles:**
   - organisation: `owner`, `admin`, `viewer`, `member`
   - workspace: `workspace_admin`, `workspace_developer`,
     `workspace_viewer`
   - role assignments may carry an expiry timestamp
3. **Workspaces:** create/rename/pause/resume/archive/restore; purpose
   presets (`project`, `team`, `app`, `environment`, `sandbox`) only seed
   defaults; immutable slug; keys, limits, budgets and spend belong to a
   workspace. Archive requires live keys revoked first; history/spend remain.
4. **API key lifecycle:** workspace keys vs personal keys; states
   active/disabled/revoked/expired; create/list with filters and cursor
   pagination, rotate, enable/disable, revoke; secret shown once only; personal
   keys stop when the holder's workspace role ends, workspace keys continue.
5. **Sensitive operations require a dashboard session** (e.g. granting org
   admin/workspace admin, changing sign-in settings, alert destinations);
   admin keys receive `session_required`.
6. **Model/provider access policy:** per-workspace allow-lists and
   organisation policies; effective policy is the tightest intersection;
   availability state per workspace as in ADR-006.
7. **Review-before-apply:** any access-reducing change returns
   `409 review_required` with a review payload (`changes`, providers narrowed,
   keys losing models, keys suspended, limits lowered, budgets lowered,
   non-compliant keys) and a digest. The same request with
   `acknowledge: <digest>` applies it; a stale digest is rejected. Optional
   remediation can clamp key expiry to bounded choices and report effects.
   Non-reducing changes apply immediately.
8. **Policy as code:** export policy as YAML; dashboard can plan and apply a
   policy file.
9. **Identity:** OIDC SSO with group-to-role mapping, account linking,
   require-SSO and confirmation for sensitive changes; SCIM 2.0 provisioning
   with disable holds and conflict codes; group default budgets; recovery
   paths for master key/password material.
10. **Workload identity:** token files exchanged for short-lived Bedrock,
    OpenAI, Anthropic and Vertex credentials; a configured principal takes
    precedence over a stored provider key without fallback.

## Consequences

### Positive

- Enterprises get workspace isolation, least-privilege roles and auditable
  changes without a separate control service.
- Two-step review prevents accidental lockouts and is scriptable.
- Identity provider integration removes manual user management.

### Negative / trade-offs

- Control-plane table count and authz tests grow substantially.
- Review digests need deterministic serialisation and concurrency handling.
- OIDC/SCIM add provider-specific configuration surface.

### Follow-ups

- Issues #138 (control-plane/keys/workspaces), #139 (review workflow),
  #140 (SSO/SCIM/workload identity).
- Add audit-log wiring (ADR-010) to every mutation.
- Document preset permissions in one generated table.

## References

- ADR-006: Model identity, discovery and provider routing order
- ADR-008: Budgets, limits and cost-governance semantics
- ADR-010: Privacy-first observability and OpenTelemetry
- `docs/roadmap.md` — Phase 2: Governance
