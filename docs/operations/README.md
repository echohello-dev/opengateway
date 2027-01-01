# Production operations

Operational guide for deploying OpenGateway on Kubernetes with the
[`helm/opengateway`](../../helm/opengateway) chart. Implements ADR-012
(production deployment and secret custody).

| Doc | What it covers |
|---|---|
| [helm-chart.md](helm-chart.md) | Chart install, bundled vs external stores, `helm test`, kind smoke test |
| [secrets.md](secrets.md) | Production key set, file/RWX and AWS KMS KEK custody, rotation |
| [migrations.md](migrations.md) | Single/multi-replica upgrades, migration modes, failed-upgrade recovery, catalogue/release checks |
| [backup-restore.md](backup-restore.md) | Backup contents, clean-place restore, rehearsal for file and KMS KEK, verification |
| [https-reverse-proxy.md](https-reverse-proxy.md) | TLS termination, streaming no-buffering, timeouts/body size, trusted proxies, loopback default |
| [security-hardening.md](security-hardening.md) | Hardening checklist and pod/container controls |
| [outbound-hosts.md](outbound-hosts.md) | Egress hosts/ports for DB, Redis, providers, KMS, future IdP/SMTP/webhooks |
| [troubleshooting.md](troubleshooting.md) | Common install, migration, KEK, networking and streaming failures |
| [config-file-mode.md](config-file-mode.md) | Decision and supported posture for config-file / static mode and batch jobs |
| [supply-chain.md](supply-chain.md) | Container build metadata, SBOM/provenance attestations, digest pinning |
| [../sso.md](../sso.md) | Dashboard OIDC SSO setup, break-glass recovery and identity trust boundaries |
| [../scim.md](../scim.md) | SCIM 2.0 provisioning tokens, disable holds and group role/budget mapping |

## Gateway capability notes

The current gateway reads configuration from environment variables (see
[configuration.md](../configuration.md)). It consumes `ROOT_KEY`
(mapped from the chart's `master-key`), `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `DATABASE_URL`, `REDIS_URL`, `ROUTES_JSON`,
`HOST`, `PORT`, `WORKERS`, `LOG_LEVEL`, `ENABLE_METRICS`,
`REQUIRE_AUTH`, `RATE_LIMIT_RPS`, `RATE_LIMIT_BURST`,
`TLS_CERT_FILE`/`TLS_KEY_FILE`.

The chart also provisions the forward-compatible key slots
(`FINGERPRINT_KEY`, `VERIFIER_ROOT`, `PASSWORD_PEPPER`), KEK wiring
(`CREDENTIAL_KEK_*`), `PUBLIC_URL` and `TRUSTED_PROXIES`. Those are
documented where this release does not yet consume them, rather than
pretending features exist. In particular:

- Provider credentials are currently env-only; the encrypted credential
  store and KEK consumption land with issue #137. The chart and backup
  procedures already cover both file and KMS KEK custody paths.
- The web dashboard is served at `/dashboard` by both servers (issue #143);
  see [../dashboard.md](../dashboard.md) for HTTPS/location guidance.
- Virtual keys/budgets come from the Postgres `virtual_keys` table.
  Request traces and the control-plane audit log are implemented
  (ADR-010, issues #141/#142): traces use the Postgres `trace_entries`
  table or local SQLite, and audit events use `audit_log` or local SQLite.
  Backups dump the whole database, so both tables are captured
  automatically; include the SQLite trace/audit files when using the
  embedded default.
- No config-file parser exists yet; see
  [config-file-mode.md](config-file-mode.md) for the supported static
  posture and chart `deploymentMode: static`.

## What is not verified in this repository's CI/local run

The chart templates, scripts and client-side validation are checked with
`helm lint`, `helm template` and shell syntax checks. The chart's
acceptance items that need a live cluster and a full Mojo image build
(`helm install` on kind, `helm test`, and a live backup/restore
rehearsal) are documented step-by-step and should be run in the release
rehearsal environment; see [backup-restore.md](backup-restore.md) and
[helm-chart.md](helm-chart.md).
