# Security hardening checklist

Use this checklist before exposing a release to production traffic.

## Gateway pod and container

- [ ] Runs as non-root uid/gid `1000` (`runAsNonRoot`, `runAsUser`,
      `runAsGroup`, `fsGroup`).
- [ ] Root filesystem is read-only (`readOnlyRootFilesystem: true`) with
      only `/tmp` `emptyDir` writable (and the read-only KEK mount).
- [ ] All Linux capabilities dropped (`capabilities.drop: [ALL]`).
- [ ] `allowPrivilegeEscalation: false`.
- [ ] `seccompProfile: RuntimeDefault`.
- [ ] No Kubernetes API access: `automountServiceAccountToken: false`
      on the Pod and ServiceAccount.
- [ ] Resource requests and limits set; HPA (if enabled) has CPU
      requests.
- [ ] Startup/readiness/liveness probes configured on `/health`.
- [ ] Rolling update `maxUnavailable: 0`, PDB enabled, topology spread
      across nodes for `replicaCount >= 2`.
- [ ] `image` pinned by digest (`image.digest`) or immutable tag;
      supply-chain attestations available (see
      [supply-chain.md](supply-chain.md)).

## Bundled stores (if used)

- [ ] Postgres and Redis containers run non-root, drop `ALL`
      capabilities, no privilege escalation, seccomp `RuntimeDefault`.
- [ ] NetworkPolicies isolate Postgres/Redis ingress to gateway pods
      only; gateway egress is restricted (DNS, 443, 5432, 6379).
- [ ] Persistence enabled with a backed-up storage class (or managed
      stores used instead).
- [ ] Bundled store credentials are in Secrets, not values; prefer
      `postgres.auth.existingSecret` (keys `password`, `database-url`).
- [ ] For HA/production, consider external managed Postgres/Redis with
      TLS and automated backups.

## Application safeguards

- [ ] `MAX_JSON_BODY_BYTES`, `MAX_DECOMPRESSED_BODY_BYTES`,
      `MAX_COMPRESSION_RATIO` and `MAX_CONTENT_ENCODING_LAYERS` reviewed for
      expected request sizes (defaults 10 MiB raw / 32 MiB decoded / ratio
      100 / 1 layer).
- [ ] JSON clients send `Content-Type: application/json` (or
      `application/*+json`); other media types are rejected.
- [ ] `GUARDRAILS_JSON` / `GUARDRAIL_EXECUTION` reviewed; deny/modify rules
      use `fail_closed: true` (default). Streaming output guardrails are
      chunk-level only; use non-streaming where whole-message inspection is
      required.
- [ ] Guardrail admin rules (`/admin/v1/guardrails`) are runtime/process-local;
      use declarative config for multi-replica consistency and restrict
      `policies:write`.
- [ ] `OUTBOUND_ALLOW_PRIVATE_NETWORKS` is **false** in production;
      `OUTBOUND_ALLOWED_HOSTS` only lists required operator destinations.
      Alert webhooks, OIDC endpoints, OTLP exporters and provider base URLs
      are validated/pinned by the central outbound policy.
- [ ] Only OIDC SSO is available; SAML is not implemented. Restrict IdP group
      administration because mapped groups can grant admin roles.

## Secrets and key custody

- [ ] Production key set present: master key, fingerprint key,
      verifier root, password pepper (see [secrets.md](secrets.md)).
- [ ] Keys are 256-bit random values stored in a Secret managed out of
      band (`gateway.existingSecret`) or via `secrets.create=true` with
      an encrypted values pipeline — never committed.
- [ ] Provider API keys stored in the Secret, not image/values.
- [ ] Credential KEK is **not** in the database backup or gateway
      Secret: file KEK on a protected RWX/PVC (with snapshot/backup) or
      AWS KMS with deletion protection and least-privilege IAM/IRSA.
- [ ] No Kubernetes API token mounted; for KMS use IRSA/Pod Identity
      scoped to the key.
- [ ] Backups of `secrets.json` and `credential-kek` are encrypted at
      rest and access-controlled.

## Network and ingress

- [ ] `gateway.publicUrl` is HTTPS (chart validation rejects HTTP by
      default) with no path/query; TLS certificate valid for that host.
- [ ] Ingress disables response/request buffering for SSE, sets body
      size and read/send timeouts aligned with workload, and overwrites
      untrusted forwarding headers.
- [ ] `/metrics` restricted to monitoring if exposed through ingress.
- [ ] Egress allow-list matches [outbound-hosts.md](outbound-hosts.md);
      block arbitrary internet egress where possible.
- [ ] Local/dev listeners stay loopback-only unless intentionally
      exposed (`HOST` env); container/pod binds only inside cluster
      network.

## Database, migrations and operations

- [ ] Migrations applied before rolling multi-replica Deployment; pods
      run read-only `python -m opengateway.migrate check`.
- [ ] Backup taken before upgrades; restore rehearsal passed for the
      active KEK mode (file or KMS).
- [ ] `helm test` passes after install/upgrade.
- [ ] Upgrade/rollback runbook and failed-upgrade recovery reviewed
      ([migrations.md](migrations.md)).
- [ ] `migrations.mode=manual` for multi-replica production upgrades.
- [ ] No debug settings (`DEBUG=false`; don't expose `HTTP3_ENABLED` —
      current Mojo build fails closed when set).

## Runtime platform

- [ ] Kubernetes >= 1.25 with NetworkPolicy enforcement (CNI that
      implements policies; kind's default CNI does not enforce them —
      use Calico/Cilium for real verification).
- [ ] Pod Security Admission `restricted` profile compatible.
- [ ] Metrics/logs collection configured without logging bearer tokens
      or provider keys.
