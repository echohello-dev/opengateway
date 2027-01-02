# Upgrade and migration runbook

OpenGateway stores virtual keys, budgets and usage in Postgres. Schema
changes are idempotent (`CREATE TABLE IF NOT EXISTS`,
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`) and are applied by:

```bash
python -m opengateway.migrate migrate   # apply schema + migrations (writes)
python -m opengateway.migrate check     # verify compatibility (read-only)
```

Both read `DATABASE_URL` from the environment and exit non-zero on
failure. The chart runs `check` as an initContainer on every gateway pod
when a database is configured; `check` never mutates the database, so a
new pod cannot start against an unmigrated schema and an old pod cannot
start against a schema missing columns it needs.

Migration modes in the chart:

| `migrations.mode` | Behavior | Recommended for |
|---|---|---|
| `manual` (default) | No Helm hook. Operator runs `migrate`; pods run `check`. | Multi-replica upgrades, production |
| `hook` | The chart runs one `migrate` Job per release revision alongside the other resources; pods wait on `check`. | Single-replica installs, local clusters |

## Single-replica upgrade

```bash
# 1. Back up first (see backup-restore.md)
NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backup-pre-upgrade scripts/backup.sh

# 2. Apply migrations (hook mode does this automatically on helm upgrade)
#    manual mode: run a one-off Job using the new image
kubectl -n opengateway run og-migrate --rm -it --restart=Never \
  --labels=app.kubernetes.io/name=opengateway,app.kubernetes.io/instance=og,app.kubernetes.io/component=migrate \
  --image=<new-image> --env=DATABASE_URL=... -- \
  python -m opengateway.migrate migrate
#    or apply the rendered chart Job from the target release values.

# 3. Upgrade the release
helm upgrade og helm/opengateway -n opengateway -f values-prod.yaml

# 4. Verify
kubectl -n opengateway rollout status deploy/og-opengateway
helm test og -n opengateway
```

A rolling single-replica upgrade briefly has no gateway pod; schedule a
maintenance window or use `replicaCount: 2` for zero-downtime.

## Multi-replica upgrade (safe sequence)

ADR-012: migrations must not run under old replicas. With the chart's
additive-only migrations the sequence is:

1. **Back up:** run `scripts/backup.sh` and record the backup path.
2. **Freeze writes if the migration is not backward compatible.** For
   this release migrations are additive (`max_cost_usd` column), so old
   replicas keep working. If a future release adds destructive changes,
   scale the Deployment to 0 first or use a blue/green namespace.
3. **Apply migrations** with a manual Job using the **new** image and the
   release's `DATABASE_URL` Secret:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: og-migrate-<version>
  namespace: opengateway
spec:
  backoffLimit: 3
  template:
    metadata:
      labels:
        # Required: the bundled Postgres NetworkPolicy only admits the
        # gateway and migrate components of this release.
        app.kubernetes.io/name: opengateway
        app.kubernetes.io/instance: og
        app.kubernetes.io/component: migrate
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
        runAsGroup: 1000
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: migrate
          image: <new-image>
          command: ["python", "-m", "opengateway.migrate", "migrate"]
          env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: og-opengateway-postgres-auth   # or external Secret
                  key: database-url
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: ["ALL"]}
          volumeMounts:
            - {name: tmp, mountPath: /tmp}
      volumes:
        - name: tmp
          emptyDir: {}
```

4. **Confirm** the Job completed: `kubectl -n opengateway logs job/og-migrate-<version>`
   and verify with a read-only check Job
   (`command: ["python", "-m", "opengateway.migrate", "check"]`).
5. **Roll the Deployment** with `helm upgrade` (or
   `kubectl rollout restart` if only the image tag changed).
   `maxUnavailable: 0`, `maxSurge: 1` and `preStop` drain old pods;
   new pods' `check` initContainer must pass before they become Ready.
   Keep at least `minAvailable: 1` (PDB).
6. **Verify:** `helm test`, watch readiness/error metrics, exercise one
   unary and one streaming request with a virtual key, check budget
   increments in Postgres:
   `SELECT key_id, budget_used FROM virtual_keys ORDER BY key_id;`.

## Failed-upgrade recovery

| Failure | Recovery |
|---|---|
| Migration Job fails (connection/schema error) | Fix `DATABASE_URL`/network policy, re-run the idempotent `migrate` Job. Old replicas stay running if you have not rolled the Deployment. |
| New pods stuck in `Init:0/1` (`schema check failed`) | `kubectl logs <pod> -c migrate-check`; run `migrate` with the intended image; if the schema is ahead of the binary, roll back the image or apply the matching migration. |
| New pods CrashLoop after migration | `kubectl rollout undo deploy/<fullname>` / `helm rollback <release> <revision>` only if the schema is backward compatible. Additive migrations allow old binary to run. If not compatible, restore the pre-upgrade backup (see backup-restore.md) before rolling back. |
| Bad config values (public URL validation, KMS key) | `helm rollback` restores the previous rendered manifests; chart validation fails closed at template time before cluster mutation. |
| Helm release stuck `pending-upgrade` after an interrupted upgrade | Inspect `helm history`; if no resources changed, `helm rollback` or delete the stuck migration Job (`kubectl delete job -l app.kubernetes.io/instance=<release>`) and retry `helm upgrade --atomic` (or rollback). |
| Image pull or readiness failure | Check `kubectl describe pod`; roll back with `helm rollback` while keeping data intact. |

Backup restoration is the recovery path of last resort; always take a
backup before upgrades and rehearse restore periodically.

## Catalogue / route changes and approval flow

There is no admin/catalogue control-plane API in this release. Model
routes and pricing are declarative via `ROUTES_JSON`
(`gateway.routes` in the chart) and provider keys. Treat changes to
`gateway.routes` as code-reviewed configuration: open a PR/change
request, review pricing/model allow-lists, then roll out via
`helm upgrade` (config checksum annotation rolls pods). A future
catalogue/model approval flow should reuse this review gate before
mutating control-plane state.

## Release update checks (opt-out)

The current gateway makes **no** outbound update/telemetry checks and
has no update-check client or opt-in, so there is nothing to opt out of
today. Container rebuilds are driven by the repository's release and
container workflows (see [supply-chain.md](supply-chain.md)). If an
update check is added later, ADR-012 requires it to be documented and
opt-out; keep egress allow-lists in
[outbound-hosts.md](outbound-hosts.md) updated when that happens.


## Control-plane schema

`python -m opengateway.migrate migrate` also creates the Postgres
`control_plane_state` table (workspaces, roles, keys and review audit) and
adds `virtual_keys.workspace_id` for deployments using the legacy virtual-key
table. `check` verifies the `virtual_keys.workspace_id` column; without
`DATABASE_URL`, the control plane falls back to embedded SQLite at
`CONTROL_PLANE_DB_PATH`. See [../control-plane.md](../control-plane.md).
