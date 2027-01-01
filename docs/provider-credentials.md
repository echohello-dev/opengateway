# Provider credentials, key pools and workload identity

Production deployments store upstream provider credentials once, encrypted
at rest, and dispatch requests through a single resolution path. This page
covers the credential store (issue #137 / ADR-012), key pools, workload
identity principals and the backup/rotation procedures. The full control-plane
roles/workspaces API is a follow-up (#138); the management endpoints here are
the minimal admin surface needed to operate the store.

## Credential kinds and names

Credential names follow each provider's environment variable name so a saved
credential can replace an environment variable of the same name. Kinds are:

| Kind | Meaning |
|---|---|
| `key` | Provider API key (for example `OPENAI_API_KEY`). |
| `companion` | Non-secret provider setting such as region, project, resource name or base URL. |
| `bearer-token` | Static or short-lived bearer token (for example `AWS_BEARER_TOKEN_BEDROCK`). |
| `slot` | Credential slot used by key pools or temporary/session credentials (for example `OPENAI_API_KEY_1`, `AWS_SESSION_TOKEN`). |

Known names and their default kinds:

| Provider | Credential names |
|---|---|
| `openai` | `OPENAI_API_KEY` (key), `OPENAI_PROJECT_ID`, `OPENAI_ORGANIZATION`, `OPENAI_BASE_URL` (companion) |
| `anthropic` | `ANTHROPIC_API_KEY` (key), `ANTHROPIC_BASE_URL`, `ANTHROPIC_VERSION` (companion) |
| `bedrock` | `AWS_BEARER_TOKEN_BEDROCK` (bearer-token), `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` (key), `AWS_SESSION_TOKEN`, `AWS_WEB_IDENTITY_TOKEN_FILE` (slot), `AWS_REGION`, `AWS_ROLE_ARN` (companion) |
| `vertex` | `VERTEX_ACCESS_TOKEN` (bearer-token), `VERTEX_PROJECT`, `VERTEX_LOCATION`, `VERTEX_RESOURCE_NAME` (companion), `GOOGLE_APPLICATION_CREDENTIALS` (slot) |

A primary credential can also carry companion settings at save time (for
example `companion: {"OPENAI_PROJECT_ID": "proj-123"}`). Companion resolution
checks a stored credential named after the setting, then attached companion
settings, then the environment variable of that name.

## Resolution precedence and sources

For provider dispatch the order is:

1. **Workload identity principal** for the provider. A configured principal
   wins over stored and environment credentials and **never** falls back to
   them when its token exchange fails.
2. **Provider key pool** entry (when a pool is configured for the provider).
   Each entry references a credential name resolved with store-over-environment.
3. **Stored credential** in the encrypted store.
4. **Environment variable** of the same credential name (process environment
   or `.env`).
5. **Unset**.

For any credential name, the store wins over the environment variable of the
same name. Listing reports `source` as `store`, `environment` or `unset`
without reading, decrypting or returning the value. The result objects use
`<redacted>` in their `repr`; values are never logged or returned after save.

## Encryption at rest (KEK)

Stored credentials live in an encrypted JSON file (`CREDENTIAL_STORE_PATH`,
default `./provider-credentials.json`). The file contains metadata and
encrypted envelopes only. Configure a key-encryption key (KEK) with exactly
one of:

- **File KEK** — `CREDENTIAL_KEK_FILE=/path/to/credential-kek`: a file shared
  by all replicas (for example an RWX volume claim). The gateway refuses
  symlinks and group/world-readable KEK files, and KEK generation creates a
  new owner-only file atomically. Generate a 256-bit key with owner-only
  permissions:
  ```bash
  openssl rand 32 > /path/to/credential-kek
  chmod 600 /path/to/credential-kek
  ```
- **AWS KMS** — `CREDENTIAL_KMS_KEY_ID=<key-id-or-arn>` and optionally
  `CREDENTIAL_KMS_REGION` (the Helm chart renders these names; the legacy
  `CREDENTIAL_KEK_KMS_KEY_ID` alias is also accepted). `boto3` is included in
  the runtime image. KMS is called with an explicit `KeyId` and an
  `EncryptionContext` binding the credential name and KEK id on both Encrypt
  and Decrypt.

Each saved credential gets a fresh random 256-bit data key. The data key is
wrapped by the KEK (file wrapper or AWS KMS) and the credential payload is
encrypted with a standard AEAD: **AES-256-GCM** from the vetted
`cryptography` library, using a unique random 96-bit nonce per seal and a
128-bit authentication tag. The envelope is versioned (`v: 2`,
`alg: envelope-aes-256-gcm`); the credential name and KEK id are authenticated
associated data (AAD for file/derived KEKs, KMS `EncryptionContext` plus
explicit `KeyId` for KMS). A wrong KEK, tampered ciphertext/tag/nonce, or an
envelope swapped between credential records fails before plaintext is
returned.

Legacy `v: 1` envelopes produced by the previous HMAC-SHA256 counter-mode
construction remain decryptable for migration; all new writes and any save
produce `v: 2`. Run the reseal path to migrate existing records. Store writes
use a process-global lock plus `fcntl.flock` around a temp-file + atomic rename
so concurrent replicas/threads cannot lose updates; a reseal rewrites all
records in one atomic store transaction and aborts untouched on error. The
SQLite alert store is created owner-only (`0700` directory / `0600` database).

Saving without a configured KEK fails with a configuration error; configuring
both a KEK file and KMS fails explicitly. A database/state backup does not
contain the KEK, so one stolen backup cannot expose provider credentials.

### Acceptance behaviour

- Credentials persist to the store file and survive a process restart.
- They decrypt again only with the matching KEK/KMS key; a wrong KEK raises a
  decryption error.
- Listing and save responses never contain secret values or companion values.

## Backup and restore guidance

Back up the encrypted credential store file (or its volume) together with the
rest of the gateway state, but keep the KEK **separate** from that backup:

- **File KEK:** back up the KEK file to a separate secret store/volume, restrict
  access, and ensure all replicas mount the same file. A store backup restored
  without the matching KEK is deliberately unreadable.
- **AWS KMS:** back up the store file; do not export the KMS key. Restore in an
  account/region where the same KMS key id (or re-pointed alias) is available.
  KMS key rotation keeps old wrapped data keys decryptable.
- Rehearse restore into a clean environment: restore the store file and KEK,
  then verify `/admin/v1/provider-credentials` reports `source: store` and make
  a test model call.

**Rotate the KEK itself (online):**

1. Configure the new KEK as the primary (`CREDENTIAL_KEK_FILE` or
   `CREDENTIAL_KMS_KEY_ID`) and the old KEK as
   `CREDENTIAL_KEK_FILE_PREVIOUS` or `CREDENTIAL_KMS_KEY_ID_PREVIOUS`.
   New writes use the primary; reads accept either wrapper based on the
   envelope `key_id`.
2. Re-encrypt existing records atomically:

   ```bash
   python -m opengateway.migrate reseal-credentials
   # or over HTTP / CLI:
   curl -X POST "$GATEWAY/admin/v1/provider-credentials/reseal" -H "Authorization: Bearer $ROOT_KEY"
   og providers credentials reseal
   ```

   `--force` re-encrypts even records already on the current format/KEK.
3. Confirm `remaining_legacy` is `0`, remove the previous KEK setting, and
   delete the old KEK material once backups no longer need it.

## Replace/remove rotation flow across replicas

All replicas must share the same KEK and credential store path (shared volume
or an external store mounted at the same path). The store is written with an
atomic temp-file + rename and owner-only permissions, and reads happen per
resolution, so a replace takes effect without restarting replicas.

**Replace a provider key (rolling rotation):**

1. Save the new value under the same credential name:
   ```bash
   curl -X PUT "$GATEWAY/admin/v1/provider-credentials/OPENAI_API_KEY" \
     -H "Authorization: Bearer $ROOT_KEY" \
     -H "Content-Type: application/json" \
     -d '{"provider":"openai","value":"sk-new-key"}'
   ```
   The response contains only metadata (`source: store`), never the value.
   An upsert preserves `created_at`, updates `updated_at`, and encrypts a new
   envelope/data key.
2. Confirm the list reports `source: store` and send a test request. Replicas
   pick up the atomic file replacement on their next resolution.
3. Remove the old value from any environment/secret manifest. The store entry
   continues to win over any remaining env var of the same name.

**Remove a saved key (return to environment/unset):**

```bash
curl -X DELETE "$GATEWAY/admin/v1/provider-credentials/OPENAI_API_KEY" \
  -H "Authorization: Bearer $ROOT_KEY"
```

The response reports whether a record was deleted and the resulting source
(`environment` if the env var is set, otherwise `unset`). If you are removing
a credential used by a key pool, replace it with another saved/env credential
or update the pool configuration first so requests do not hit a missing entry.

## Management endpoints

Admin/root keys only (`is_admin`); inference virtual keys are rejected with
`403 permission_denied`. All endpoints are under `/admin/v1/`:

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/admin/v1/provider-credentials` | List secret-free summaries (`name`, `provider`, `kind`, `source`, `updated_at`, `companion_keys`) plus provider spec table. |
| `GET` | `/admin/v1/provider-credentials/{name}` | Summary for one credential, or `404 not_found`. |
| `POST` | `/admin/v1/provider-credentials` | Create/save a credential (`name`, `provider`, optional `kind`, `value`, optional `companion` object). Returns `201` and metadata only. |
| `PUT` | `/admin/v1/provider-credentials/{name}` | Upsert/replace a credential by path name. Returns metadata only. |
| `DELETE` | `/admin/v1/provider-credentials/{name}` | Remove a stored record; returns `deleted` and resulting source. |
| `POST` | `/admin/v1/provider-credentials/reseal` | Re-encrypt stored envelopes to the current AEAD format/primary KEK (`force` optional). |
| `GET` | `/admin/v1/provider-key-pools` | Secret-free key-pool health snapshot (optional `?workspace_id=...`). |
| `GET` | `/admin/v1/provider-health` | Secret-free provider/deployment circuit-breaker and health snapshot. |
| `GET` | `/admin/v1/workload-identities` | Configured principal metadata (no token file contents). |

Administrative credentials use the same `Authorization: Bearer` header model
as the rest of the control plane. Root key, admin keys with the
`credential-admin`/`admin` presets (or `credentials:*` scopes) and dashboard
sessions with an active org role are accepted; inference keys are rejected
with `403 permission_denied`. See [control-plane.md](control-plane.md).

## Workload identity principals

Workload identity lets a deployment exchange a mounted OIDC/JWT token file for
short-lived provider credentials instead of storing a long-lived provider key.
Configure principals with `WORKLOAD_IDENTITIES_JSON` (a JSON array):

```json
[
  {
    "id": "ci-openai",
    "provider": "openai",
    "token_file": "/var/run/secrets/og/token.jwt",
    "audience": "https://gateway.example.com",
    "exchange_url": "https://auth.openai.com/oauth/token"
  },
  {
    "id": "ci-bedrock",
    "provider": "bedrock",
    "token_file": "/var/run/secrets/og/token.jwt",
    "role_arn": "arn:aws:iam::123456789012:role/opengateway",
    "region": "us-west-2"
  }
]
```

Validation rules (enforced when settings/config are parsed):

- `provider` is one of `openai`, `anthropic`, `bedrock`, `vertex`; exactly one
  principal per provider and unique principal ids.
- `token_file` is required and non-empty.
- `bedrock` requires `role_arn` (and optional `region`, default `us-east-1`,
  `session_name`, default `opengateway`).
- `vertex` requires `audience` or `project`.
- `openai` / `anthropic` require `audience` or `exchange_url`.

**Exchange documented and tested:**

- **OpenAI / Anthropic:** RFC 8693 OAuth 2.0 token exchange form `POST` to
  `exchange_url` (defaults: OpenAI `https://auth.openai.com/oauth/token`,
  Anthropic `https://api.anthropic.com/v1/oauth/token`). Sends
  `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`,
  `subject_token`, `subject_token_type`, and `audience`; expects JSON
  `access_token` (and optional `expires_in`) and uses it as the provider API key.
- **Bedrock:** AWS STS `AssumeRoleWithWebIdentity` form `POST` to
  `https://sts.<region>.amazonaws.com/` with `RoleArn`, `RoleSessionName` and
  `WebIdentityToken`. Parses `AccessKeyId`, `SecretAccessKey`, `SessionToken`
  and `Expiration` from the XML response. The resulting temporary credential is
  exposed with those fields (the adapter can consume them when installed).
- **Vertex:** Google STS token exchange form `POST` to
  `https://sts.googleapis.com/v1/token` with
  `scope=https://www.googleapis.com/auth/cloud-platform`, `audience` (or
  `project`), and `subject_token`; expects JSON `access_token` and uses it as
  the provider bearer credential.

Tokens are read from `token_file` fresh and exchanged on demand; successful
exchanges are cached until shortly before expiry, failures are not cached and
are never replaced with a stored/environment key. Tests cover all four
providers and prove both dispatch resolution and the upload preflight fail
with `WorkloadIdentityError`/`503 provider_not_configured` rather than falling
back to a saved or environment key. Invalid/missing token files
and provider errors map to `503 provider_not_configured`
(`configuration_error`) with a `workload identity unavailable for provider ...`
message; the raw token is never put in the error or logs. The OpenAI and
Bedrock adapters are covered by tests using stubbed HTTP responses.

## Provider key pools

Configure pools from a YAML or JSON file with `PROVIDER_KEY_POOLS_FILE`:

```yaml
key_pools:
  - provider: openai
    strategy: fill-first       # fill-first, rotate, weighted or health-aware
    cooldown_seconds: 60
    entries:
      - id: key-1
        credential: OPENAI_API_KEY_1
        availability: global
      - id: key-2
        credential: OPENAI_API_KEY_2
        availability: [workspace-a, workspace-b]
```

or inline with `PROVIDER_KEY_POOLS_JSON` (same object, JSON syntax). Each
provider can have one pool; entries reference credential names resolved through
the store-over-environment precedence. `availability` is either `global`
(default) or a non-empty workspace allow-list. When a request has no workspace
context, only `global` entries are eligible; when a workspace id is present, an
entry is eligible if it is global or its allow-list contains that workspace.
`VirtualKey.workspace_id` is the request context today and will be populated by
the control-plane workspaces work (#138).

Strategies and health:

- **`fill-first`**: pick the first eligible, healthy entry in config order.
- **`rotate`**: round-robin across eligible entries, advancing a per-pool cursor.
- **`weighted`**: weighted random selection over eligible entries using each
  entry's finite non-negative `weight` (default `1.0`). Zero-weight entries are
  used only when no positive-weight entry is eligible; all-zero weights fall
  back to uniform selection.
- **`health-aware`**: weighted selection where each entry's weight is scaled by
  its recent success rate. Entries at or above the pool's
  `failure_rate_threshold` (default `0.5`, `min_requests` default `5`,
  `failure_window_seconds` default `60`) are heavily downweighted.
- **Session / prompt-cache affinity**: set `affinity_ttl_seconds` (default
  `300`) and dispatch with a continuation or session identifier; a successful
  entry is bound per workspace for that identifier and preferred while healthy.
  Failures unbind the affinity, stale bindings expire, and bindings are scoped
  by workspace so tenants cannot collide.
- **Cooldown**: a retryable credential failure (`401`, `403`, `429`, `5xx`,
  connection/timeout) cools the selected entry for `cooldown_seconds`. A
  successful call clears a cooldown. Non-retryable request errors (`400`, `404`,
  etc.) do not cool the credential.
- **Health generation**: the pool and each entry carry a generation counter
  that increments whenever health changes (failure/cooldown start, cooldown
  expiry, cooldown cleared by success, non-retryable failure). Management
  snapshots expose weights, generations, failures, successes, failure rate and
  remaining cooldown without secret values.
- **Dispatch retry**: non-streaming dispatch retries another healthy pool entry
  in the same request after a retryable credential failure before falling back
  to another provider or returning `upstream_error`. Streaming marks the entry
  cooldown on failure; the next request selects the next healthy entry.
- Health state is shared across requests in the process (the pool manager and
  provider health tracker are process-wide singletons) and resets on restart;
  multi-replica shared health is a follow-up with the production deployment
  work in #146. Provider/deployment breakers use the same attribution rules:
  caller mistakes and policy errors never count against an entry, retryable
  credential errors cool the key, and deployment errors open the breaker only
  after percentage or consecutive-failure thresholds.

## Configuration summary

| Variable | Default | Description |
|---|---|---|
| `CREDENTIAL_STORE_PATH` | `provider-credentials.json` | Encrypted credential store file path. |
| `CREDENTIAL_KEK_FILE` | _(unset)_ | Path to the primary file KEK. Mutually exclusive with KMS. |
| `CREDENTIAL_KEK_FILE_PREVIOUS` | _(unset)_ | Previous file KEK accepted for reads during KEK rotation. |
| `CREDENTIAL_KMS_KEY_ID` | _(unset)_ | AWS KMS key id/ARN for envelope encryption. Requires `boto3`. |
| `CREDENTIAL_KMS_KEY_ID_PREVIOUS` | _(unset)_ | Previous KMS key id/ARN accepted for reads during KEK rotation. |
| `CREDENTIAL_KMS_REGION` | _(unset)_ | AWS region for KMS client. |
| `PROVIDER_KEY_POOLS_FILE` | _(unset)_ | YAML/JSON key-pool config file path. |
| `PROVIDER_KEY_POOLS_JSON` | _(unset)_ | Inline JSON key-pool configuration. |
| `WORKLOAD_IDENTITIES_JSON` | _(unset)_ | Inline JSON workload identity principal list. |

Out of scope here (follow-ups): Helm deployment/secrets/migrations (#146)
and budgets/alerts (#135–#136).
