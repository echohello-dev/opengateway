# Troubleshooting

## Install / template failures

**`gateway.publicUrl must use https://` or `must be scheme://host[:port]`**
The chart validates `gateway.publicUrl`. Use `https://host[:port]` with
no path/query. For local smoke tests only, set
`gateway.allowInsecureHttp=true` (see `values-kind.yaml`).

**`credentialKek.kms.keyId is required` / `region is required`**
KMS mode needs both values. For local clusters without AWS, use
`credentialKek.mode=file` (single-node kind can use `ReadWriteOnce`).

**`gateway.existingSecret must be set when secrets.create=false`**
Create the Secret (production key set; see
[secrets.md](secrets.md)) or set `secrets.create=true` with all key
values (local only) / use `values-kind.yaml`.

**Pods Pending on `kek` PVC**
Default file KEK PVC requests `ReadWriteMany`. Many local/default
storage classes only support `ReadWriteOnce`. For single-node local
clusters set `credentialKek.file.accessModes=[ReadWriteOnce]` (as
`values-kind.yaml` does) or provide `credentialKek.file.existingClaim`
backed by RWX storage.

## Pods not starting

**Init container `migrate-check` fails (`schema check failed` or
connection refused)**
Pods run `python -m opengateway.migrate check`. Check logs:

```bash
kubectl -n opengateway logs <pod> -c migrate-check
```

If `DATABASE_URL` is wrong fix the Secret/values; if tables/columns are
missing, apply migrations with the release image
(`python -m opengateway.migrate migrate`, see
[migrations.md](migrations.md)) and let the pod retry. In manual mode
this is expected on a brand-new install until the migration Job has run.

**Pods `CrashLoopBackOff` with no init failure**
Check `kubectl logs <pod>`. Common causes:
- `HOST`/`PORT` misconfigured (chart sets `HOST=0.0.0.0`, `PORT=8080`);
  binding loopback inside a pod makes the Service unreachable.
- `HTTP3_ENABLED` set (current Mojo build intentionally fails closed
  because the h3 driver is not integrated).
- Missing/invalid `ROUTES_JSON` (bad JSON causes settings validation
  failure).
- Cannot write to `/tmp` (should not happen; chart mounts `emptyDir` at
  `/tmp` and sets read-only rootfs).

**Gateway Service has no endpoints / `helm test` fails**
Check readiness (`kubectl describe pod`, `/health`). Ensure port names
match (`http`), NetworkPolicy allows ingress on the gateway port, and
the test Pod can reach the Service (DNS). The test Pod uses Python
stdlib `urllib` against
`http://<fullname>:<service.port>/health`; if you changed
`service.port`, it still targets that port.

**Bundled Postgres/Redis permission errors**
Chart defaults use Alpine image UIDs (`70` for Postgres, `999` for
Redis). If you changed image tags/distros, align
`postgres.podSecurityContext`/`securityContext` and Redis equivalents
with the image's non-root UID, and check PVC ownership (`fsGroup`).

## Network / egress

**Provider calls fail with connection errors**
NetworkPolicy only allows TCP 443 to external hosts plus DNS. If you use
a custom `OPENAI_BASE_URL`/`ANTHROPIC_BASE_URL` on another port or an
in-cluster mock, add it via `networkPolicy.extraEgress`. For external
Postgres/Redis on non-default ports also add extraEgress. Verify the
provider base URL and outbound allow-list in
[outbound-hosts.md](outbound-hosts.md).

**External database/Redis unreachable**
The gateway egress policy allows 5432/6379 only (plus DNS/443). Add
extraEgress for custom ports and ensure the database NetworkPolicy/firewall
accepts the pod CIDR.

**Streams arrive all at once / clients time out**
Proxy buffering or short timeouts. Ensure ingress annotations disable
buffering (`proxy-buffering: "off"`) and timeouts are long enough; see
[https-reverse-proxy.md](https-reverse-proxy.md). Check the response has
`X-Accel-Buffering: no` and `Content-Type: text/event-stream`.

## Secrets / KEK

**File KEK not visible in pod**
The chart mounts the PVC read-only at `credentialKek.mountPath` and sets
`CREDENTIAL_KEK_FILE`. Confirm the file exists at
`/etc/opengateway/kek/credential-kek` inside the PVC and permissions
allow uid 1000 (or `fsGroup` 1000) to read it. Populate it with a helper
pod (see [secrets.md](secrets.md)).

**KMS calls fail (when credential encryption is enabled)**
Check ServiceAccount annotations (`credentialKek.kms.serviceAccountAnnotations`
or `serviceAccount.annotations`) and that the role has KMS permissions
on `credentialKek.kms.keyId`. Confirm `AWS_REGION` and optional
`AWS_ENDPOINT_URL_KMS`. Note the current gateway does not call KMS yet;
KMS env is provisioned for issue #137.

**Secret change didn't roll pods**
The chart checksums the Secret only when `secrets.create=true`. For
externally managed Secrets, run
`kubectl -n opengateway rollout restart deploy/<fullname>`.

## Backup / restore

**Backup fails reading `credential-kek`**
Ensure at least one gateway pod is Running and the KEK file exists at
`KEK_PATH` (default `/etc/opengateway/kek/credential-kek`). In KMS mode
use `KEK_MODE=kms` so no file is read.

**Restore verification finds a budget/key mismatch**
Check that the right backup directory was restored (`backup.json`
records release/image) and that `verify.json` matches; restoring into a
database that was not empty can merge rows. Recreate the clean
environment and restore again. If `verify-restore.sh` reports
expectations `unverified`, the backup lacks both `virtual_keys_count` and
`budget_used_sum` (or the dump snapshot could not be parsed); take a new
backup or compare the restored rows manually before treating recovery as
verified.

**Restore verification says the gateway is scaled to 0 or fails readiness**
`restore.sh` intentionally leaves the gateway scaled to 0. Run
`scripts/verify-restore.sh --offline` for data-only checks, then scale the
gateway up and run full `scripts/verify-restore.sh`; only a healthy
rollout with `/health` ok reports full recovery. Pod lookup errors are
discovery failures, not skipped checks.

**`restore.sh` can't restore bundled Redis**
Bundled Redis restore requires a persistent PVC and scales the Redis
Deployment to 0, waits for terminal pod deletion, restores through a
temporary Job, then verifies the expected key count before and after a
restart. Check `kubectl -n <namespace> logs job/og-redis-restore` and
PVC attachment if the Job fails; Redis remains scaled down on failure.
`redis-verify.json` (or `REDIS_EXPECTED_KEYS`) is required for verification.

**`restore.sh` refuses external Redis**
External Redis restore never flushes a shared target. Provision a fresh
dedicated Redis target and set `REDIS_RESTORE_MODE=import` with
`REDIS_RESTORE_IMPORT_CMD`, or set `REDIS_RESTORE_MODE=skip` to leave Redis
untouched and record an incomplete restore. Use a provider-managed
snapshot restore for existing shared instances.
