# Outbound hosts and ports

Allow-list egress for the gateway and its bundled stores. The chart's
NetworkPolicy already permits DNS (53), HTTPS (443), Postgres (5432) and
Redis (6379); add `networkPolicy.extraEgress` for non-standard ports or
private endpoints. Cloud firewalls/VPC security groups should mirror
this list.

## Gateway

| Destination | Port / protocol | When | Notes |
|---|---|---|---|
| Kubernetes DNS (CoreDNS service IPs) | 53 UDP/TCP | Always | Resolve service and external names. |
| Postgres host (`<release>-postgres` or external host) | 5432 TCP (or custom) | When `DATABASE_URL` is set | Virtual keys, budgets, usage; future audit/traces. |
| Redis host (`<release>-redis` or external host) | 6379 TCP (or custom) | When `REDIS_URL` is set | Distributed per-key rate limiting (fails open). |
| `api.openai.com` | 443 TCP | OpenAI provider used | Override with `OPENAI_BASE_URL` (e.g. Azure/proxy/local mock); add that host to egress allow-list. |
| `api.anthropic.com` | 443 TCP | Anthropic provider used | Override with `ANTHROPIC_BASE_URL`; add that host to egress allow-list. |
| AWS Bedrock `bedrock-runtime.<region>.amazonaws.com` | 443 TCP | Future Bedrock adapter (`bedrock/*`) | Adapter is routed but not implemented in this release. |
| AWS KMS `kms.<region>.amazonaws.com` (or `credentialKek.kms.endpoint`) | 443 TCP | `credentialKek.mode=kms` and encrypted credential store (issue #137) | The gateway calls KMS Encrypt/Decrypt with credential-bound EncryptionContext. Include VPC endpoint host if used. |

Additional operator-configured outbound destinations:

| Destination | Port / protocol | When | Notes |
|---|---|---|---|
| OIDC discovery/token/JWKS/userinfo endpoints | 443 TCP (HTTPS) | Dashboard OIDC SSO configured | Validated by the central outbound policy; private/local IdPs require `OUTBOUND_ALLOW_PRIVATE_NETWORKS=1` for tests/local dev. |
| OTLP collector and named drain endpoints | 443/4318 TCP | `OTEL_EXPORTER_OTLP_*` or named drain env configured | Collector endpoint must be HTTPS unless private override is enabled; destinations are DNS-checked and pinned. |
| Provider/custom base URLs (`OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, stored companion/custom provider base URL) | 443 TCP (or configured) | When overridden | SSRF-checked; private/loopback targets refused unless private-network override is enabled. |
| Alert webhooks (Slack/custom) | 443 TCP (HTTPS) | Alert channel configured | Host allowlist (`hooks.slack.com` + `ALERT_WEBHOOK_ALLOWED_HOSTS`/`OUTBOUND_ALLOWED_HOSTS`), DNS-checked and IP-pinned. |
| SMTP relay (`SMTP_HOST`) | 587/465 TCP | Alert email configured | STARTTLS required by default; TLS failure aborts delivery. |

No other outbound connections are made by the current gateway. It does
not call home, send telemetry, or perform release update checks
([migrations.md](migrations.md)). Adding providers or webhooks later
must update this table.

## Bundled Postgres

| Destination | Port | Notes |
|---|---|---|
| DNS | 53 | Only egress allowed by chart NetworkPolicy. |

No external egress required. Outbound archiving/backups are performed by
the operator (`scripts/backup.sh` runs inside/through `kubectl`, not
from the Postgres pod).

## Bundled Redis

| Destination | Port | Notes |
|---|---|---|
| DNS | 53 | Only egress allowed by chart NetworkPolicy. |

No external egress required.

## Operator / control plane (not in-cluster pods)

| Destination | Purpose |
|---|---|
| Container registry (e.g. `ghcr.io`) | Pull gateway image. |
| Your secret manager / cloud API | External Secrets, SOPS/KMS, Vault; out-of-band key custody. |
| Object storage / backup target | Encrypted backup archives. |

## Future integrations (not implemented yet)

These are not configured by the current gateway but are listed so
allow-lists can be planned and updated when the features land:

| Integration | Typical destination | Port |
|---|---|---|
| AWS Bedrock / other cloud providers | Provider regional endpoints | 443 TCP |
| SAML SSO | SAML IdP metadata/SSO endpoints (SAML is not implemented; only OIDC ships) | 443 TCP |

Keep egress denied by default where possible and add each host as a
feature is enabled. The gateway's central outbound guard independently
blocks private/loopback/link-local/metadata destinations even if egress is
permitted; `OUTBOUND_ALLOW_PRIVATE_NETWORKS=1` is a local/test-only override.
