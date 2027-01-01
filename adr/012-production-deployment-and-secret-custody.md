# ADR-012: Production deployment and secret custody

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway ships a Dockerfile and compose stack, but production teams need a
hardened Kubernetes deployment, multi-replica safety, secret custody and
backup/restore procedures. Provider credentials stored in the gateway must be
encrypted with a key that is separate from the database backup. Multi-replica
rollouts must not run database migrations under old replicas.

## Decision

1. **Helm chart** for Kubernetes production deployments with:
   - non-root uid/gid 1000, read-only root filesystem, all caps dropped,
     `seccompProfile: RuntimeDefault`, no service-account token mounted
   - NetworkPolicies for bundled Postgres/Redis
   - PDB, topology spread, optional HPA, graceful rollout
   - bundled or external Postgres/Redis; migration mode that runs migrations
     manually then checks schema compatibility at startup for multi-replica
   - ingress/TLS, validated public URL, trusted proxy configuration
   - readiness/liveness probes and `helm test`
2. **Production key set:** master key (recovery/sign-in), fingerprint key
   (caller identity in audit), verifier root (API key/session verification),
   password pepper, plus a credential KEK either as a file on an RWX volume
   claim or in AWS KMS. All replicas share these keys.
3. **Provider credential store:** encrypted at rest; saved key wins over env
   of the same name; never returned after creation; support key kinds
   (key, companion, bearer-token, slot), workload identity principals and
   YAML key pools (`fill-first` / `rotate`, availability, health generations,
   cooldowns). Provider keys are never logged.
4. **Config-file deployment mode** (separate from managed mode): a gateway
   started from a config file uses that file's static virtual keys/master
   key, supports batch jobs, and disables the admin/budget/rate-limit control
   plane. Document this posture explicitly.
5. **Backup/restore:** backup includes state stores, volume claim state,
   audit log, credential KEK; restore into a clean environment and verify
   sign-in, keys, budgets and traces. Provide a rehearsal procedure.
6. **Upgrade/migration runbook** for single and multi-replica deployments,
   including failed-upgrade recovery, catalogue approval flow and release
   update checks (opt-out).
7. **HTTPS/reverse proxy requirements:** streaming responses must not be
   buffered, body-size/timeout alignment, trusted proxy headers and
   loopback-only local default.
8. **Outbound hosts documentation** for databases, providers, identity
   provider, SMTP and alert webhooks; optional publish of supply-chain
   metadata for the container image.

## Consequences

### Positive

- Teams can run OpenGateway in production with hardened defaults.
- Key separation means one stolen database backup does not expose provider
  credentials.
- Multi-replica upgrades are safe and documented.

### Negative / trade-offs

- Helm chart and key management add operational surface.
- KMS and file-KEK paths require separate tests.
- Config-file mode is a second deployment posture to keep tested.

### Follow-ups

- Issue #146 (Helm/secrets/migrations) and #137 (credential store/key pools).
- Add restore rehearsal to CI/release checklist.
- Document bundled vs external store trade-offs.

## References

- ADR-008: Budgets, limits and cost-governance semantics
- ADR-009: Workspaces, roles and control plane
- `docs/roadmap.md` — Phase 4: Distribution and operations
