# Helm chart deployment

The chart lives at [`helm/opengateway`](../../helm/opengateway) and
targets Kubernetes 1.25+.

## Local cluster smoke test (kind / k3s)

`scripts/kind-smoke.sh` runs the whole rehearsal on a throwaway kind
cluster that it creates and deletes: install, `helm test`, upgrade,
backup and restore into a clean namespace. CI runs it for chart, script
and gateway changes. Build the image first, then run the script:

```bash
docker build --platform linux/amd64 --provenance=false -t opengateway:mojo .
scripts/kind-smoke.sh
```

To do it by hand:

```bash
docker build --platform linux/amd64 --provenance=false -t opengateway:mojo .
kind create cluster --name opengateway
kind load docker-image opengateway:mojo --name opengateway

helm install og helm/opengateway -n opengateway --create-namespace \
  -f helm/opengateway/values-kind.yaml

kubectl -n opengateway rollout status deploy/og-opengateway
kubectl -n opengateway get pods,jobs,pvc,networkpolicy
helm test og -n opengateway
```

On an arm64 host (Apple Silicon), `kind load` reports success but imports
nothing for the amd64 image. Import it into the node instead:

```bash
docker save --platform linux/amd64 opengateway:mojo |
  docker exec -i opengateway-control-plane \
    ctr -n k8s.io images import --platform linux/amd64 -
```

`values-kind.yaml` uses one replica, bundled Postgres (no persistence) and
Redis (persistent, so restore can be rehearsed), a chart-run migration
Job, a `ReadWriteOnce` KEK PVC and
`http://localhost:8080` (explicitly allowed for local smoke tests). It
creates dev-only secrets. With port-forward
(`kubectl -n opengateway port-forward svc/og-opengateway 8080:8080`) you
can verify `/health` and `/v1/chat/completions`.

## Bundled vs external stores

### Bundled (default)

- Postgres 16 StatefulSet with a PVC (`postgres.persistence.size`,
  `storageClassName`) and chart-managed auth Secret. If
  `postgres.auth.password` is empty, a random password is generated once
  and preserved across upgrades via Helm `lookup`; for production prefer
  `postgres.auth.existingSecret` (must contain keys `password` and
  `database-url`).
- Redis 7 Deployment with an append-only `/data` PVC
  (`redis.persistence.*`). Redis is used for distributed per-key rate
  limits; it fails open and is not the system of record for keys/budgets.
- NetworkPolicies restrict Postgres (5432) and Redis (6379) ingress to
  gateway pods only. Gateway egress is limited to DNS, HTTPS/443,
  Postgres and Redis (plus `networkPolicy.extraEgress`).

Trade-offs: bundled stores simplify local install and single-team
deployments, but you own backups, upgrades, storage class, HA (both are
single-replica) and Postgres/Redis patching. For production HA use
managed Postgres/Redis.

### External

```yaml
postgres:
  enabled: false
  external:
    existingSecret: my-db-credentials
    existingSecretKey: url
    # or url: postgresql://...
redis:
  enabled: false
  external:
    existingSecret: my-redis-credentials
    existingSecretKey: url
```

Prefer `existingSecret` so credentials are not stored in values. With
external stores the bundled StatefulSet/Deployment/PVC/NetworkPolicies
are not rendered; the gateway egress policy still allows TCP 5432 and
6379 (and configurable `networkPolicy.extraEgress` for non-default
ports). Apply your own NetworkPolicy/firewall for the managed services.

## Migrations

`migrations.mode=manual` (default) renders no migration hook. Run
`python -m opengateway.migrate migrate` as a Job/one-off pod before
upgrading the Deployment; every pod runs
`python -m opengateway.migrate check` in an initContainer. See
[migrations.md](migrations.md).

`migrations.mode=hook` renders one migration Job per release revision,
created with the other resources; gateway pods wait in the `check`
initContainer until it finishes. It is not a Helm hook, because a
pre-install hook would run before the ServiceAccount, ConfigMap, Secret
and bundled Postgres exist. Suitable for single-replica or early installs; for
multi-replica upgrades use `manual` so old replicas drain before the
schema changes.

If neither bundled Postgres nor `postgres.external.*` is configured (or
`deploymentMode: static`), DATABASE_URL, the initContainer and the
migration Job are omitted.

## Ingress and TLS

Set `gateway.publicUrl` to the HTTPS URL callers use; the chart rejects
HTTP unless `gateway.allowInsecureHttp=true` and rejects paths/queries.
`ingress.enabled=true` derives the host from `gateway.publicUrl` (unless
`ingress.host` is set), uses `ingress.tls.secretName` (or
`<fullname>-tls`), and ships nginx annotations that disable response and
request buffering and raise timeouts to 600s, with a 10m body limit.
Adjust annotations for your ingress controller. See
[https-reverse-proxy.md](https-reverse-proxy.md).

## Probes, rollout and scaling

- Startup, readiness and liveness probes hit `GET /health` on the named
  `http` port. The readiness probe is the pod readiness gate for
  `helm install --wait` and rollouts.
- Rolling updates default to `maxUnavailable: 0`, `maxSurge: 1`, with a
  10-second `preStop` sleep and `terminationGracePeriodSeconds: 30` for
  endpoint drain.
- PDB (`minAvailable: 1` by default) and a soft hostname topology spread
  constraint protect availability across replicas.
- `hpa.enabled=true` creates an `autoscaling/v2` HPA and omits the
  Deployment `replicas` field. Ensure metrics-server is installed. CPU
  requests must be set (default 100m) for CPU utilization targets.
- `helm test` runs a Pod that GETs `/health` through the Service using
  Python's standard library (the image has no curl).

## Hardening defaults

Every gateway pod/container sets non-root uid/gid 1000, read-only root
filesystem, dropped `ALL` capabilities, `allowPrivilegeEscalation:
false`, seccomp `RuntimeDefault`, no service-account token, and a
writable `/tmp` `emptyDir`. The ServiceAccount also sets
`automountServiceAccountToken: false`; annotations can be supplied for
IRSA/KMS.

## Values reference

See [`helm/opengateway/values.yaml`](../../helm/opengateway/values.yaml)
for all values and comments. The chart README has the most common ones.
