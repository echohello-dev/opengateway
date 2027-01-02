# OpenGateway Helm chart

Production-oriented Helm chart for OpenGateway (ADR-012). It deploys a
hardened, multi-replica gateway with bundled or external Postgres/Redis,
schema migration hooks/checks, NetworkPolicies, PDB, topology spread,
optional HPA and Ingress/TLS.

Full operational docs live in [`docs/operations/`](../../docs/operations/README.md).

## Quick start (kind / k3s, bundled stores)

Build the image locally first (or set `image.repository`/`image.tag` to a
registry image you can pull):

```bash
docker build --platform linux/amd64 --provenance=false -t opengateway:mojo .
kind create cluster --name opengateway
kind load docker-image opengateway:mojo --name opengateway

helm install og ./helm/opengateway -n opengateway --create-namespace \
  -f ./helm/opengateway/values-kind.yaml

kubectl -n opengateway rollout status deploy/og-opengateway
helm test og -n opengateway
```

On an arm64 host (Apple Silicon), `kind load` reports success but imports
nothing for the amd64 image. Import it into the node instead:

```bash
docker save --platform linux/amd64 opengateway:mojo |
  docker exec -i opengateway-control-plane \
    ctr -n k8s.io images import --platform linux/amd64 -
```

`scripts/kind-smoke.sh` runs install, upgrade, backup and restore on a
throwaway cluster.

`values-kind.yaml` is for local smoke tests only: it creates dev secrets,
allows HTTP for `http://localhost:8080`, disables Postgres persistence, PDB
and topology spread, and has the chart run migrations. Do not use it in production.

## Production install

```bash
# 1. Create the production key set Secret out of band (or set secrets.create=true)
kubectl create namespace opengateway
kubectl -n opengateway create secret generic opengateway-secrets \
  --from-literal=master-key="$(openssl rand -hex 32)" \
  --from-literal=fingerprint-key="$(openssl rand -hex 32)" \
  --from-literal=verifier-root="$(openssl rand -hex 32)" \
  --from-literal=password-pepper="$(openssl rand -hex 32)" \
  --from-literal=openai-api-key="$OPENAI_API_KEY" \
  --from-literal=anthropic-api-key="$ANTHROPIC_API_KEY"

# 2. Populate the credential KEK PVC (file path) or configure AWS KMS.
#    See docs/operations/secrets.md.

# 3. Install. Default migrations.mode=manual is recommended for multi-replica.
helm install og ./helm/opengateway -n opengateway \
  --set gateway.publicUrl=https://gateway.example.com \
  --set ingress.enabled=true

# 4. Apply migrations (manual Job / one-off pod), then confirm pods are Ready.
#    See docs/operations/migrations.md.
```

For a single-replica install `--set migrations.mode=hook` has the chart
run a migration Job on each install and upgrade. Every gateway pod still runs
the read-only `python -m opengateway.migrate check` initContainer before
starting.

## Key values

| Value | Default | Notes |
|---|---|---|
| `deploymentMode` | `managed` | `managed` (DB/Redis) or `static` (config/env posture; see docs). |
| `replicaCount` | `2` | Ignored when `hpa.enabled=true`. |
| `gateway.publicUrl` | `https://gateway.example.com` | Validated: `scheme://host[:port]`, HTTPS unless `allowInsecureHttp=true`. |
| `gateway.existingSecret` | `opengateway-secrets` | Secret with `master-key`, `fingerprint-key`, `verifier-root`, `password-pepper`, provider keys. |
| `secrets.create` | `false` | Create the Secret from `secrets.*` values instead of using `existingSecret`. |
| `credentialKek.mode` | `file` | `file` (RWX/PVC mount at `credentialKek.mountPath`) or `kms` (`keyId` + `region` required). |
| `postgres.enabled` | `true` | Bundled Postgres StatefulSet; set `false` and use `postgres.external.*` for managed DB. |
| `redis.enabled` | `true` | Bundled Redis; set `false` and use `redis.external.*` for managed Redis. |
| `migrations.mode` | `manual` | `manual` (operator Job + pod `check`) or `hook` (chart Job per revision + pod `check`). |
| `networkPolicy.enabled` | `true` | Gateway egress allow-list + isolation of bundled Postgres/Redis. |
| `ingress.enabled` | `false` | Sets streaming-safe nginx annotations; host defaults to `gateway.publicUrl` host. |
| `hpa.enabled` | `false` | Optional CPU/memory HPA. |
| `pdb.enabled` | `true` | PodDisruptionBudget. |
| `topologySpreadConstraints.enabled` | `true` | One-per-node soft spread by default. |
| `helmTest.enabled` | `true` | Creates the `helm test` health-check Pod. |

The bundled Postgres `StatefulSet` and Redis `Deployment` also run
non-root with dropped capabilities and seccomp `RuntimeDefault`;
Postgres uses `runAsUser: 70` (Alpine postgres UID) and Redis `999` by
default, both overridable under `postgres.*` / `redis.*`.

## Hardening defaults

- Gateway pod: uid/gid `1000`, `runAsNonRoot`, read-only rootfs,
  `allowPrivilegeEscalation: false`, caps `drop: [ALL]`,
  `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`,
  `/tmp` `emptyDir`.
- No Kubernetes API access is required by the gateway.
- `helm template` fails closed on invalid/non-HTTPS public URLs, unknown
  modes, or KMS mode without a key id/region.

## Validation

```bash
helm lint ./helm/opengateway
helm lint ./helm/opengateway -f ./helm/opengateway/values-kind.yaml
helm template og ./helm/opengateway -f ./helm/opengateway/values-kind.yaml >/dev/null
helm template og ./helm/opengateway --set ingress.enabled=true --set hpa.enabled=true >/dev/null
```
