# Backup, restore and rehearsal

ADR-012 requires backups of every state store, the key set, the
credential KEK, request traces and the control-plane audit log, restored
into a clean environment and verified.

## What is backed up

| Item | Where it lives | Backup method | Notes |
|---|---|---|---|
| Virtual keys, budgets, usage | Postgres `virtual_keys` | `pg_dump --clean --if-exists` (whole DB) | Whole-DB dump also captures future audit/trace tables (`audit_log`, `traces`, `request_traces`) without script changes. |
| Request traces | Postgres `trace_entries` (when `TRACE_STORE=postgres` or `DATABASE_URL` is set) or local SQLite `TRACE_DB_PATH` (default `.opengateway/traces.sqlite3`) | Whole-DB dump or include the SQLite file + `-wal`/`-shm` (consistent snapshot while stopped/`.backup`) | Captured prompt/response text, if enabled, is sensitive and inherits backup encryption/access controls. Captured text is opt-in; metadata is default. |
| Audit log | Postgres `audit_log` (when `AUDIT_STORE=postgres` or `DATABASE_URL` is set) or local SQLite `AUDIT_DB_PATH` (default `.opengateway/audit.sqlite3`) | Whole-DB dump or include the SQLite file + `-wal`/`-shm` | Control-plane mutations and auth attempts (actor/action/target/timestamp), never provider secrets or model request content. Retention sweeps age/event/count caps. |
| Rate-limit counters | Redis `/data` | `/data` tar archive (bundled) or RDB (external) | Ephemeral; losing them resets rate-limit windows, keys/budgets are unaffected. |
| Production key set + provider keys | Kubernetes Secret | Secret JSON (base64) | **Contains key material.** Stored `chmod 600`; encrypt the backup at rest. |
| Credential KEK (file mode) | RWX/PVC file `/etc/opengateway/kek/credential-kek` | Copied file (`credential-kek`) | Must be stored separately from the database backup and encrypted at rest. |
| Credential KEK (KMS mode) | AWS KMS | Metadata only (`kek-kms.json`: key id, region) | KMS key material is not exportable; protect key with deletion protection + AWS backup/KMS policy and restore into an account/region that can use it. |

Scripts:

- `scripts/backup.sh` — captures the items above into a timestamped
  directory and writes `backup.json` + `verify.json` (expected
  `virtual_keys_count`, `budget_used_sum`).
- `scripts/restore.sh` — restores Secret, Postgres, Redis and file KEK
  into a clean release; scales gateway down during restore.
- `scripts/verify-restore.sh` — checks `/health`, `virtual_keys` rows,
  compares with `verify.json`, and reports optional audit/trace tables.

Scripts require `kubectl`, plus `python3`; direct mode (`MODE=direct`
with `DATABASE_URL`/`REDIS_URL`) uses `pg_dump`/`psql`/`redis-cli`.

## Backup

```bash
NAMESPACE=opengateway RELEASE=og \
BACKUP_DIR=./backups/og-$(date -u +%Y%m%dT%H%M%SZ) \
KEK_MODE=file scripts/backup.sh

# KMS mode records metadata only
NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backups/og-kms-... \
KEK_MODE=kms scripts/backup.sh
```

The script auto-detects the gateway Secret and Postgres/Redis pods via
`app.kubernetes.io/instance=<release>` labels. For external stores set
`DATABASE_URL` / `REDIS_URL` (and optionally `SECRET_NAME`). Store the
backup directory encrypted and access-controlled because `secrets.json`
and `credential-kek` are sensitive.

For production, also schedule provider-native snapshots of the
Postgres/Redis volumes (EBS CSI snapshots, RDS automated backups, etc.)
as a second line of defense; the logical dump is portable and is what
the rehearsal verifies.

## Clean-place restore

A clean-place restore requires a freshly installed release with the
same namespace/release name (or edited metadata) and empty stores:

1. Create a new namespace and install the release **with the gateway
   scaled to zero** (`--set replicaCount=0`) so no pod writes to the
   database while restoring. Prefer `--set migrations.mode=manual`.
   Keep `postgres.enabled=true`/`redis.enabled=true` if using bundled
   stores, or point `postgres.external.*`/`redis.external.*` at empty
   managed instances. Do not let the gateway initContainer `check` block
   restore: scaling to 0 prevents pods from starting until data is back.
2. Run restore:

```bash
NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backups/og-... \
KEK_MODE=file scripts/restore.sh
```

   The script scales the gateway to 0 if needed, restores the Secret,
   applies the SQL dump with `ON_ERROR_STOP=1`, reloads Redis `/data`,
   and populates the KEK PVC with a short-lived helper pod
   (`KUBECTL_RESTORE_IMAGE`, default `busybox:1.36`). For KMS mode it
   verifies the metadata and relies on the same KMS key being accessible.
3. Scale the gateway back to the desired replica count
   (`kubectl -n opengateway scale deploy/og-opengateway --replicas=2`),
   or `helm upgrade` with your production values. InitContainers run
   `python -m opengateway.migrate check` and should pass against the
   restored schema. If the backup predates a schema migration, run the
   matching `migrate` Job after restore and before scaling up.
4. Verify:

```bash
NAMESPACE=opengateway RELEASE=og ./scripts/verify-restore.sh ./backups/og-...
```

`verify-restore.sh` checks `/health`, prints key count + budget sum,
compares against `verify.json`, and lists any audit/trace tables. Then
perform application-level checks:

- **Sign-in / authorization:** `curl -H "Authorization: Bearer $ROOT_KEY"`
  against `/v1/chat/completions` with a test model and confirm a seeded
  virtual key still authenticates (or `SELECT key_id, revoked_at FROM virtual_keys`).
- **Keys and budgets:** confirm key rows, `models`, `max_budget`,
  `max_cost_usd` and `budget_used` match the backup expectations.
- **Traces/audit:** query recent rows via the read APIs
  (`GET /observability/traces` and `GET /admin/v1/audit`) or SQL
  (`trace_entries`/`audit_log` on Postgres; the SQLite files) and confirm
  counts are non-zero for the restored window. Audit events should show the
  restored mutations/auth attempts with actor, action and target.

## Rehearsal procedure (acceptance criterion)

Run this in a disposable namespace/cluster before each release that
touches schema or storage:

### File-KEK rehearsal

1. On a seeded dev release, create a virtual key row with a known
   `budget_used` and `max_budget` (or use existing data), and generate
   the KEK file in its PVC.
2. `KEK_MODE=file scripts/backup.sh` and inspect the directory
   (`postgres.sql`, `redis-data.tar`, `secrets.json`, `credential-kek`,
   `backup.json`, `verify.json`).
3. Create a clean namespace/release (step 1 above), run
   `KEK_MODE=file scripts/restore.sh`, scale gateway up.
4. Run `scripts/verify-restore.sh`. Confirm health, key count, budget
   sum, and compare the restored `credential-kek` checksum with the
   backup (`sha256sum`).
5. Confirm the restored root key authorizes a request and that a
   restored virtual key is accepted.

### KMS-KEK rehearsal

1. Use a test KMS key (or LocalStack endpoint via
   `credentialKek.kms.endpoint`) and install with
   `credentialKek.mode=kms`, `keyId`, `region` and IRSA/Pod Identity
   annotations.
2. `KEK_MODE=kms scripts/backup.sh`; confirm `kek-kms.json` records the
   mode/key id/region and no key material.
3. Restore into a clean namespace with access to the same KMS key;
   run `KEK_MODE=kms scripts/restore.sh` and
   `scripts/verify-restore.sh`.
4. Confirm the restored workload identity can call KMS (once the
   credential store consumes it, decrypt a test credential) and that
   keys/budgets/traces verify.

Record the rehearsal result and backup digest in the release checklist.
Because KMS keys cannot be exported, the rehearsal proves key
availability/authorization and database restoration, not key material
copying.
