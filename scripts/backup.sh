#!/usr/bin/env bash
# Back up an OpenGateway Kubernetes release (ADR-012).
#
# Captures:
#   - Postgres (virtual keys, budgets, and any audit/trace tables present)
#   - Redis (distributed rate-limit state; bundled /data volume archive)
#   - Gateway Secret (production key set + provider keys)
#   - Credential KEK: file copied from the RWX/PVC path, or KMS metadata
#   - backup.json with release metadata for restore verification
#
# Usage:
#   NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backup-$(date -u +%Y%m%dT%H%M%SZ) \
#     scripts/backup.sh
#
# File-based KEK is the default. For KMS pass KEK_MODE=kms together with
# KEK_KMS_KEY_ID and KEK_KMS_REGION (or let the script read them from the
# gateway Deployment). Direct (non-Kubernetes) Postgres/Redis backup is
# supported when DATABASE_URL / REDIS_URL are set and MODE=direct.

set -euo pipefail

MODE="${MODE:-k8s}"
NAMESPACE="${NAMESPACE:-opengateway}"
RELEASE="${RELEASE:-opengateway}"
BACKUP_DIR="${BACKUP_DIR:-backup-$(date -u +%Y%m%dT%H%M%SZ)}"
KEK_MODE="${KEK_MODE:-file}"
KEK_PATH="${KEK_PATH:-/etc/opengateway/kek/credential-kek}"

log() { printf '[backup] %s\n' "$*" >&2; }
die() { printf '[backup] error: %s\n' "$*" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

backup_direct() {
  command -v pg_dump >/dev/null || die "pg_dump not found for MODE=direct"
  [ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL is required for MODE=direct"
  log "dumping Postgres directly"
  pg_dump --no-owner --no-privileges --clean --if-exists "$DATABASE_URL" > "$BACKUP_DIR/postgres.sql"
  if command -v psql >/dev/null; then
    keys_count="$(psql "$DATABASE_URL" -Atqc "SELECT count(*) FROM virtual_keys" 2>/dev/null || true)"
    budget_sum="$(psql "$DATABASE_URL" -Atqc "SELECT COALESCE(sum(budget_used),0) FROM virtual_keys" 2>/dev/null || true)"
    python3 - "$BACKUP_DIR/verify.json" "$keys_count" "$budget_sum" <<'PYV'
import json, sys
out = {}
if sys.argv[2]:
    out["virtual_keys_count"] = int(sys.argv[2])
if sys.argv[3]:
    out["budget_used_sum"] = float(sys.argv[3])
json.dump(out, open(sys.argv[1], "w"), indent=2)
PYV
  fi

  if [ -n "${REDIS_URL:-}" ]; then
    command -v redis-cli >/dev/null || die "redis-cli not found for MODE=direct"
    log "dumping Redis RDB directly"
    redis-cli -u "$REDIS_URL" --rdb "$BACKUP_DIR/redis.rdb" >/dev/null
  else
    log "REDIS_URL unset; skipping Redis (rate-limit state is ephemeral)"
  fi

  if [ "$KEK_MODE" = "file" ] && [ -n "${CREDENTIAL_KEK_FILE:-}" ] && [ -f "$CREDENTIAL_KEK_FILE" ]; then
    cp "$CREDENTIAL_KEK_FILE" "$BACKUP_DIR/credential-kek"
    chmod 600 "$BACKUP_DIR/credential-kek"
  elif [ "$KEK_MODE" = "kms" ]; then
    [ -n "${KEK_KMS_KEY_ID:-}" ] || die "KEK_KMS_KEY_ID is required for KEK_MODE=kms"
    python3 - "$BACKUP_DIR/kek-kms.json" <<'PY'
import json, os, sys
json.dump({
    "mode": "kms",
    "keyId": os.environ["KEK_KMS_KEY_ID"],
    "region": os.environ.get("KEK_KMS_REGION", ""),
    "note": "KMS key material is not exportable; protect the key with deletion protection/backup policy and restore into an account/region that can use the same key.",
}, open(sys.argv[1], "w"), indent=2)
PY
  fi
}

backup_k8s() {
  command -v kubectl >/dev/null || die "kubectl not found"
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local gateway_deploy
  gateway_deploy="$(kubectl -n "$NAMESPACE" get deploy -l "${selector},app.kubernetes.io/component=gateway" -o jsonpath='{.items[0].metadata.name}')"
  [ -n "$gateway_deploy" ] || die "gateway Deployment not found in namespace $NAMESPACE for release $RELEASE"

  # --- Gateway Secret (production key set + provider keys) ---
  local secret_name="${SECRET_NAME:-}"
  if [ -z "$secret_name" ]; then
    secret_name="$(kubectl -n "$NAMESPACE" get deploy "$gateway_deploy" -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="ROOT_KEY")].valueFrom.secretKeyRef.name}')"
  fi
  if [ -n "$secret_name" ]; then
    log "backing up Secret $secret_name (contains key material; encrypt this backup at rest)"
    kubectl -n "$NAMESPACE" get secret "$secret_name" -o json > "$BACKUP_DIR/secrets.json"
    chmod 600 "$BACKUP_DIR/secrets.json"
  else
    log "no Secret referenced by ROOT_KEY on $gateway_deploy; skipping Secret backup"
  fi

  # --- Postgres ---
  local pg_pod
  pg_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=postgres" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -n "$pg_pod" ]; then
    log "dumping Postgres from pod $pg_pod"
    kubectl -n "$NAMESPACE" exec "$pg_pod" -- sh -c \
      'pg_dump --no-owner --no-privileges --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
      > "$BACKUP_DIR/postgres.sql"
    keys_count="$(kubectl -n "$NAMESPACE" exec "$pg_pod" -- sh -c 'psql -Atqc "SELECT count(*) FROM virtual_keys" -U "$POSTGRES_USER" -d "$POSTGRES_DB"' 2>/dev/null || true)"
    budget_sum="$(kubectl -n "$NAMESPACE" exec "$pg_pod" -- sh -c 'psql -Atqc "SELECT COALESCE(sum(budget_used),0) FROM virtual_keys" -U "$POSTGRES_USER" -d "$POSTGRES_DB"' 2>/dev/null || true)"
    python3 - "$BACKUP_DIR/verify.json" "$keys_count" "$budget_sum" <<'PYV'
import json, sys
out = {}
if sys.argv[2].strip():
    out["virtual_keys_count"] = int(sys.argv[2].strip())
if sys.argv[3].strip():
    out["budget_used_sum"] = float(sys.argv[3].strip())
json.dump(out, open(sys.argv[1], "w"), indent=2)
PYV
  elif [ -n "${DATABASE_URL:-}" ]; then
    log "no bundled Postgres pod; dumping external DATABASE_URL"
    command -v pg_dump >/dev/null || die "pg_dump not found for external Postgres backup"
    pg_dump --no-owner --no-privileges --clean --if-exists "$DATABASE_URL" > "$BACKUP_DIR/postgres.sql"
  else
    log "no Postgres found for release; skipping Postgres"
  fi

  # --- Redis (bundled /data archive or external) ---
  local redis_pod
  redis_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -n "$redis_pod" ]; then
    log "archiving Redis /data from pod $redis_pod"
    kubectl -n "$NAMESPACE" exec "$redis_pod" -- sh -c 'redis-cli SAVE >/dev/null && tar -C /data -cf - .' \
      > "$BACKUP_DIR/redis-data.tar"
  elif [ -n "${REDIS_URL:-}" ]; then
    command -v redis-cli >/dev/null || die "redis-cli not found for external Redis backup"
    log "dumping external Redis RDB"
    redis-cli -u "$REDIS_URL" --rdb "$BACKUP_DIR/redis.rdb" >/dev/null
  else
    log "no Redis found for release; skipping Redis (rate-limit state is ephemeral)"
  fi

  # --- Credential KEK ---
  if [ "$KEK_MODE" = "file" ]; then
    local gw_pod
    gw_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=gateway" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
    [ -n "$gw_pod" ] || die "no gateway pod available to read KEK file $KEK_PATH"
    log "copying credential KEK file from gateway pod $gw_pod"
    kubectl -n "$NAMESPACE" exec "$gw_pod" -- cat "$KEK_PATH" > "$BACKUP_DIR/credential-kek"
    chmod 600 "$BACKUP_DIR/credential-kek"
    if [ ! -s "$BACKUP_DIR/credential-kek" ]; then
      die "credential KEK file $KEK_PATH is empty or missing"
    fi
  elif [ "$KEK_MODE" = "kms" ]; then
    local key_id region
    key_id="${KEK_KMS_KEY_ID:-$(kubectl -n "$NAMESPACE" get deploy "$gateway_deploy" -o jsonpath='{.spec.template.spec.containers[0].envFrom[0].configMapRef.name}' 2>/dev/null | xargs -I{} kubectl -n "$NAMESPACE" get configmap {} -o jsonpath='{.data.CREDENTIAL_KEK_KMS_KEY_ID}' 2>/dev/null || true)}"
    region="${KEK_KMS_REGION:-$(kubectl -n "$NAMESPACE" get deploy "$gateway_deploy" -o jsonpath='{.spec.template.spec.containers[0].envFrom[0].configMapRef.name}' 2>/dev/null | xargs -I{} kubectl -n "$NAMESPACE" get configmap {} -o jsonpath='{.data.AWS_REGION}' 2>/dev/null || true)}"
    [ -n "$key_id" ] || die "could not determine KMS key id; set KEK_KMS_KEY_ID"
    python3 - "$BACKUP_DIR/kek-kms.json" "$key_id" "$region" <<'PY'
import json, sys
json.dump({
    "mode": "kms",
    "keyId": sys.argv[2],
    "region": sys.argv[3],
    "note": "KMS key material is not exportable; protect the key with deletion protection/backup policy and restore into an account/region that can use the same key.",
}, open(sys.argv[1], "w"), indent=2)
PY
    chmod 600 "$BACKUP_DIR/kek-kms.json"
  else
    die "unsupported KEK_MODE=$KEK_MODE (expected file or kms)"
  fi

  # --- Metadata ---
  python3 - "$BACKUP_DIR/backup.json" "$NAMESPACE" "$RELEASE" "$gateway_deploy" "$KEK_MODE" <<'PY'
import datetime, json, os, subprocess, sys
out, ns, release, deploy, kek_mode = sys.argv[1:]
def run(*args):
    try:
        return subprocess.check_output(args, text=True).strip()
    except Exception:
        return ""
image = run("kubectl", "-n", ns, "get", "deploy", deploy, "-o", "jsonpath={.spec.template.spec.containers[0].image}")
json.dump({
    "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "namespace": ns,
    "release": release,
    "gatewayDeployment": deploy,
    "gatewayImage": image,
    "kekMode": kek_mode,
    "hostname": os.uname().nodename,
}, open(out, "w"), indent=2)
PY
}

if [ "$MODE" = "direct" ]; then
  backup_direct
else
  backup_k8s
fi

log "backup written to $BACKUP_DIR"
ls -lah "$BACKUP_DIR" >&2
