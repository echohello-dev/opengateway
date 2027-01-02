# Secret custody and production key set

ADR-012 separates gateway keys from the database backup and from
provider credentials. All replicas of a release share the same key set.

## Production key set

| Key slot (Secret key) | Env var | Purpose | Consumed by current gateway? |
|---|---|---|---|
| `master-key` | `ROOT_KEY` (and `MASTER_KEY`) | Master/recovery/sign-in key | **Yes** — `ROOT_KEY` is the admin bearer key |
| `fingerprint-key` | `FINGERPRINT_KEY` | Non-secret HMAC fingerprints of API/admin/SCIM keys | **Yes** (falls back to `VERIFIER_ROOT`/`ROOT_KEY` when unset) |
| `verifier-root` | `VERIFIER_ROOT` | Server-side pepper for HMAC-SHA256 hashing of API keys, admin keys, sessions, SCIM tokens, invites and device codes | **Yes** (falls back to `ROOT_KEY` when unset; set a dedicated value) |
| `password-pepper` | `PASSWORD_PEPPER` | Password hashing pepper | Reserved; not read yet |
| `openai-api-key` | `OPENAI_API_KEY` | Upstream OpenAI adapter key | **Yes** |
| `anthropic-api-key` | `ANTHROPIC_API_KEY` | Upstream Anthropic adapter key | **Yes** |

Generate at least 256 bits of entropy per symmetric key, e.g.
`openssl rand -hex 32`. Use a dedicated Secret per release
(`gateway.existingSecret` or `secrets.create=true`) managed by your
secret store (External Secrets, SOPS, Vault, cloud secret manager).
Never commit values or bake keys into images.

> **Current implementation note:** `ROOT_KEY`, `VERIFIER_ROOT`,
> `FINGERPRINT_KEY`, `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` and the
> credential KEK env vars are read by the gateway. API keys, admin keys,
> sessions, SCIM tokens, invites and device codes are stored as versioned
> peppered HMAC-SHA256 hashes (`hmac-sha256:v1:<key_id>:<digest>`) rather
> than truncated plain SHA-256. Existing legacy hashes are accepted during
> the backward-verification window (`KEY_HASH_LEGACY_UNTIL`) and upgraded
> in place on successful authentication; configure `VERIFIER_ROOT_PREVIOUS`
> while rotating the verifier pepper. Audit, the encrypted provider
> credential store and the chart's full key set are wired in. Unknown env
> vars are harmless (`Settings` ignores extras).

## Credential KEK custody

The credential KEK encrypts provider credentials at rest, separately
from the database backup. It must never be stored in Postgres, in the
gateway Secret, or in the backup directory unencrypted.

### File KEK on an RWX volume claim (`credentialKek.mode: file`)

- Default chart behavior creates PVC `<fullname>-kek` with the access
  modes in `credentialKek.file.accessModes` (default `ReadWriteMany` so
  replicas on different nodes share it; use `ReadWriteOnce` only for
  single-node/single-replica local installs). Set
  `credentialKek.file.existingClaim` to reuse a pre-provisioned claim.
- Mounted read-only at `credentialKek.mountPath` (default
  `/etc/opengateway/kek`); the chart sets
  `CREDENTIAL_KEK_FILE=/etc/opengateway/kek/credential-kek`.
- Provision the file before relying on it (or restore from backup). The
  gateway mounts the claim read-only, so write it from a one-off pod. This
  keeps an existing file:

```bash
kubectl -n opengateway run kek-init --rm -i --restart=Never --image=busybox:1.36 --overrides='{
  "spec": {
    "automountServiceAccountToken": false,
    "securityContext": {"runAsNonRoot": true, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000},
    "containers": [{
      "name": "kek-init",
      "image": "busybox:1.36",
      "command": ["sh", "-c", "umask 077; test -e /kek/credential-kek || head -c 32 /dev/urandom | base64 > /kek/credential-kek"],
      "volumeMounts": [{"name": "kek", "mountPath": "/kek"}]
    }],
    "volumes": [{"name": "kek", "persistentVolumeClaim": {"claimName": "og-opengateway-kek"}}]
  }
}'
```

(Adjust claim name to `<fullname>-kek`; the PVC has
`helm.sh/resource-policy: keep` so it survives `helm uninstall`.)

Requirements: a storage class that supports `ReadWriteMany` for
multi-node replicas; protect the PVC with storage snapshots and include
the KEK file in backups (see [backup-restore.md](backup-restore.md)).
Rotate the KEK with a two-phase rollout: configure the new file as
`CREDENTIAL_KEK_FILE` and the old file as `CREDENTIAL_KEK_FILE_PREVIOUS`
(reads accept either, new writes use the new primary), then run
`python -m opengateway.migrate reseal-credentials` (or
`POST /admin/v1/provider-credentials/reseal` / `og providers credentials reseal`)
to re-encrypt every stored envelope, and finally remove the previous KEK
setting. See [provider-credentials.md](../provider-credentials.md).

### AWS KMS KEK (`credentialKek.mode: kms`)

```yaml
credentialKek:
  mode: kms
  kms:
    keyId: arn:aws:kms:us-east-1:123456789012:key/xxxx
    region: us-east-1
    endpoint: ""   # optional, e.g. VPC endpoint or LocalStack for tests
    serviceAccountAnnotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/opengateway-kek
```

The chart sets `CREDENTIAL_KMS_KEY_ID`, `CREDENTIAL_KMS_REGION`,
`AWS_REGION` and optional `AWS_ENDPOINT_URL_KMS`. KMS key material never leaves AWS. Grant the
workload identity/IRSA role `kms:Decrypt`/`kms:GenerateDataKey` (and
`kms:DescribeKey`) on the key. On EKS use IRSA annotations via
`serviceAccount.annotations` or `credentialKek.kms.serviceAccountAnnotations`,
or EKS Pod Identity. Enable key deletion protection and a KMS key backup
policy; backups record only the key id/region because KMS keys cannot be
exported. Restoring encrypted credentials requires the same KMS key
(accessible in the restore account/region) or a documented key
re-encryption procedure.

Both KEK modes are wired into the chart's env/mount contract, the
gateway's credential store and the backup/restore scripts; see
[provider-credentials.md](../provider-credentials.md) and
[backup-restore.md](backup-restore.md).

## Rotating the gateway key set

1. Update the Secret out of band (or `secrets.*` + `helm upgrade` with
   `secrets.create=true`). The Deployment carries a secret checksum
   annotation only when the chart owns the Secret; for external Secrets
   trigger a rollout (`kubectl rollout restart deploy/<fullname>`).
2. In-flight requests keep working during the rolling update because
   `ROOT_KEY` is loaded at process start per pod; old pods drain with
   `preStop`/graceful termination.
3. Revoke old virtual keys in Postgres or rotate provider keys at the
   provider; update `openai-api-key`/`anthropic-api-key` in the Secret.
4. Rehearse restore after key rotation so the backup matches the active
   key set.

Never expose provider keys in logs; structured logs in the gateway log
model/route metadata and errors, not Authorization headers or upstream
keys.
