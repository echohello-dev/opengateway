# Config-file / static deployment mode

ADR-012 distinguishes **managed mode** (database-backed virtual keys,
budgets, rate limits and control plane) from a **config-file deployment
mode**: static virtual keys/master key, batch jobs, no admin/budget/
rate-limit control plane.

## Decision for this release

The current gateway does **not** have a config-file parser, static
virtual-key file format, batch-job CLI, or admin/budget control-plane
API. Implementing a new configuration format in the chart would invent
application behavior that does not exist. Instead this release defines
and supports the **static posture** using the gateway's existing
environment configuration, and documents the gap explicitly:

- `deploymentMode: static` in the Helm chart disables Postgres, Redis,
  migrations and their NetworkPolicies. The chart omits `DATABASE_URL`
  and `REDIS_URL`, does not render a migration hook or `migrate-check`
  initContainer, and runs the gateway root-key-only.
- Configuration is static: `ROOT_KEY` (from the production key set/
  Secret), provider keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`),
  `ROUTES_JSON` (`gateway.routes`), limits/logging, mounted as env/
  ConfigMap. Changing behavior is a new release (`helm upgrade`), not a
  runtime admin action.
- There is no admin, budget, rate-limit or virtual-key control plane in
  this posture (and none exists in the gateway today beyond the
  Postgres `virtual_keys` table). Static virtual keys are not supported
  by the current auth code: only the root key authenticates without a
  database. Adding static virtual keys / config-file parsing is a
  follow-up app change; until then, deployments that need virtual keys
  and budgets must use `deploymentMode: managed`.
- Batch jobs: the image has no batch worker entrypoint. The one batch
  operation shipped today is the schema CLI
  (`python -m opengateway.migrate migrate|check`), which runs with the
  same image and environment. Other batch jobs can run the provider
  Python packages/bridge in a Job with `command` override and the same
  static env (no `DATABASE_URL`/`REDIS_URL`), but no job orchestration is
  built into the gateway.

## Static install example

```bash
helm install og-static helm/opengateway -n opengateway-batch \
  --create-namespace \
  --set deploymentMode=static \
  --set ingress.enabled=false \
  --set replicaCount=1 \
  --set pdb.enabled=false \
  --set topologySpreadConstraints.enabled=false \
  --set gateway.existingSecret=opengateway-static-secrets \
  --set gateway.routes='[{ "model": "gpt-4o-mini", "primary": "openai" }]'
```

The Secret must contain at least `master-key` (mapped to `ROOT_KEY`);
provider keys are optional depending on routes. The config-file/static
posture intentionally has no Postgres backup (stateless), only the key
set backup; KEK custody still applies if/when provider credential
encryption is used.

## Follow-ups

- Define a versioned config-file schema (static virtual keys, expiry,
  model allow-lists) and wire it into `Settings`/auth; add a chart
  `configFile` mount when supported.
- Add batch/offline usage export or maintenance commands if needed.
- Keep this document aligned with ADR-012 when those land.
