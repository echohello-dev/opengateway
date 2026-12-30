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

## Future integrations (ADR-012 mentions; not implemented yet)

These are not configured by the current gateway but are listed so
allow-lists can be planned and updated when the features land:

| Integration | Typical destination | Port |
|---|---|---|
| Identity provider (OIDC/SAML SSO) | IdP discovery/token/JWKS endpoints | 443 TCP |
| SMTP (invites/password reset) | SMTP relay host | 587/465 TCP |
| Alert webhooks | Customer webhook/chat endpoints | 443 TCP |
| AWS Bedrock / other cloud providers | Provider regional endpoints | 443 TCP |

Keep egress denied by default where possible and add each host as a
feature is enabled.
