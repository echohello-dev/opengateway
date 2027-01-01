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

# Derive restore expectations from the dump itself so the counts and budget
# totals always describe the same snapshot as postgres.sql, even while the
# live database is changing.
write_verify_from_dump() {
  local dump="$1"
  python3 - "$dump" "$BACKUP_DIR/verify.json" <<'PYV'
import json, re, sys

dump_path, out_path = sys.argv[1], sys.argv[2]
expected = {
    "unverified": True,
    "reason": "virtual_keys rows not found in dump",
}
columns = None
idx = None
count = 0
total = 0.0
found_table = False
try:
    with open(dump_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if columns is None:
                match = re.match(
                    r"^COPY\s+(?:[A-Za-z0-9_]+\.)?virtual_keys\s+\((.*)\)\s+FROM\s+stdin;\s*$",
                    line,
                )
                if not match:
                    continue
                found_table = True
                columns = [part.strip().strip('"') for part in match.group(1).split(",")]
                if "budget_used" not in columns:
                    break
                idx = columns.index("budget_used")
                continue
            if line.startswith("\\."):
                break
            count += 1
            parts = line.rstrip("\n").split("\t")
            if idx is not None and len(parts) > idx and parts[idx] != "\\N":
                try:
                    total += float(parts[idx])
                except ValueError:
                    pass
except FileNotFoundError:
    pass
if found_table and columns is not None and idx is not None:
    expected = {"virtual_keys_count": count, "budget_used_sum": total}
json.dump(expected, open(out_path, "w"), indent=2)
PYV
}

write_redis_verify() {
  local count="$1"
  local source="$2"
  python3 - "$BACKUP_DIR/redis-verify.json" "$count" "$source" <<'PYV'
import json, sys
out_path, count, source = sys.argv[1], sys.argv[2].strip(), sys.argv[3]
try:
    value = int(count)
except ValueError:
    out = {"unverified": True, "reason": f"could not read Redis key count ({source})"}
else:
    out = {"redis_keys_count": value}
json.dump(out, open(out_path, "w"), indent=2)
PYV
}

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

backup_direct() {
  command -v pg_dump >/dev/null || die "pg_dump not found for MODE=direct"
  [ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL is required for MODE=direct"
  log "dumping Postgres directly"
  pg_dump --no-owner --no-privileges --clean --if-exists "$DATABASE_URL" > "$BACKUP_DIR/postgres.sql"
  write_verify_from_dump "$BACKUP_DIR/postgres.sql"

  if [ -n "${REDIS_URL:-}" ]; then
    command -v redis-cli >/dev/null || die "redis-cli not found for MODE=direct"
    log "dumping Redis RDB directly"
    local redis_paused=0
    if redis-cli -u "$REDIS_URL" CLIENT PAUSE 30000 WRITE >/dev/null 2>&1; then
      redis_paused=1
    fi
    redis_count="$(redis-cli -u "$REDIS_URL" DBSIZE 2>/dev/null | tr -d '\r\n' || true)"
    if ! redis-cli -u "$REDIS_URL" --rdb "$BACKUP_DIR/redis.rdb" >/dev/null; then
      if [ "$redis_paused" = "1" ]; then
        redis-cli -u "$REDIS_URL" CLIENT UNPAUSE >/dev/null 2>&1 || true
      fi
      die "direct Redis RDB dump failed"
    fi
    if [ "$redis_paused" = "1" ]; then
      redis-cli -u "$REDIS_URL" CLIENT UNPAUSE >/dev/null 2>&1 || true
    fi
    write_redis_verify "$redis_count" "direct"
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
    write_verify_from_dump "$BACKUP_DIR/postgres.sql"
  elif [ -n "${DATABASE_URL:-}" ]; then
    log "no bundled Postgres pod; dumping external DATABASE_URL"
    command -v pg_dump >/dev/null || die "pg_dump not found for external Postgres backup"
    pg_dump --no-owner --no-privileges --clean --if-exists "$DATABASE_URL" > "$BACKUP_DIR/postgres.sql"
    write_verify_from_dump "$BACKUP_DIR/postgres.sql"
  else
    log "no Postgres found for release; skipping Postgres"
  fi

  # --- Redis (bundled /data archive or external) ---
  local redis_pod
  redis_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -n "$redis_pod" ]; then
    log "archiving Redis /data from pod $redis_pod"
    if ! kubectl -n "$NAMESPACE" exec "$redis_pod" -- sh -c \
      'redis-cli SAVE >/dev/null && redis-cli CLIENT PAUSE 30000 WRITE >/dev/null'; then
      die "failed to snapshot bundled Redis before archiving"
    fi
    redis_count="$(kubectl -n "$NAMESPACE" exec "$redis_pod" -- redis-cli DBSIZE 2>/dev/null | tr -d '\r\n' || true)"
    if ! kubectl -n "$NAMESPACE" exec "$redis_pod" -- sh -c 'tar -C /data -cf - .' \
      > "$BACKUP_DIR/redis-data.tar"; then
      kubectl -n "$NAMESPACE" exec "$redis_pod" -- redis-cli CLIENT UNPAUSE >/dev/null 2>&1 || true
      die "failed to archive bundled Redis /data"
    fi
    kubectl -n "$NAMESPACE" exec "$redis_pod" -- redis-cli CLIENT UNPAUSE >/dev/null 2>&1 || true
    write_redis_verify "$redis_count" "bundled redis"
  elif [ -n "${REDIS_URL:-}" ]; then
    command -v redis-cli >/dev/null || die "redis-cli not found for external Redis backup"
    log "dumping external Redis RDB"
    local redis_paused=0
    if redis-cli -u "$REDIS_URL" CLIENT PAUSE 30000 WRITE >/dev/null 2>&1; then
      redis_paused=1
    fi
    redis_count="$(redis-cli -u "$REDIS_URL" DBSIZE 2>/dev/null | tr -d '\r\n' || true)"
    if ! redis-cli -u "$REDIS_URL" --rdb "$BACKUP_DIR/redis.rdb" >/dev/null; then
      if [ "$redis_paused" = "1" ]; then
        redis-cli -u "$REDIS_URL" CLIENT UNPAUSE >/dev/null 2>&1 || true
      fi
      die "external Redis RDB dump failed"
    fi
    if [ "$redis_paused" = "1" ]; then
      redis-cli -u "$REDIS_URL" CLIENT UNPAUSE >/dev/null 2>&1 || true
    fi
    write_redis_verify "$redis_count" "external redis"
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
