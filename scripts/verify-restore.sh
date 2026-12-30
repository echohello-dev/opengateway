#!/usr/bin/env bash
# Verify a restored OpenGateway environment (ADR-012).
#
# Offline data verification (always run):
#   - Postgres virtual_keys table exists and is queryable
#   - optional expected counts from backup/verify.json (virtual_keys_count,
#     budget_used_sum) are present and match
#   - audit/trace tables are reported if present (future stores)
#   - restore-status.json, when present, must report a complete restore
#
# Full recovery verification (default; skipped with --offline):
#   - the gateway is not intentionally scaled to 0
#   - a healthy gateway rollout is available and /health responds
#     200 {"status":"ok"}
#
# Usage:
#   NAMESPACE=opengateway RELEASE=og scripts/verify-restore.sh [--offline] [BACKUP_DIR]

set -euo pipefail

NAMESPACE="${NAMESPACE:-opengateway}"
RELEASE="${RELEASE:-opengateway}"
BACKUP_DIR="${BACKUP_DIR:-}"
DATABASE_URL="${DATABASE_URL:-}"
OFFLINE_ONLY="${VERIFY_OFFLINE_ONLY:-0}"
ARG_BACKUP_DIR=""

log() { printf '[verify] %s\n' "$*" >&2; }
die() { printf '[verify] error: %s\n' "$*" >&2; exit 1; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --offline) OFFLINE_ONLY="1" ;;
    -h | --help)
      printf 'usage: %s [--offline] [BACKUP_DIR]\n' "$0"
      exit 0
      ;;
    -*) die "unknown option: $1" ;;
    *)
      [ -z "$ARG_BACKUP_DIR" ] || die "unexpected extra argument: $1"
      ARG_BACKUP_DIR="$1"
      ;;
  esac
  shift
done
if [ -n "$ARG_BACKUP_DIR" ]; then
  BACKUP_DIR="$ARG_BACKUP_DIR"
fi

run_sql() {
  local sql="$1"
  if [ -n "$DATABASE_URL" ]; then
    command -v psql >/dev/null || die "psql not found for DATABASE_URL verification"
    psql "$DATABASE_URL" -Atqc "$sql"
    return
  fi
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local pg_pod
  local pg_out
  if ! pg_out="$(kubectl -n "$NAMESPACE" get pods \
    -l "${selector},app.kubernetes.io/component=postgres" \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover Postgres pod: $pg_out"
  fi
  pg_pod="$pg_out"
  [ -n "$pg_pod" ] || die "no Postgres pod found"
  kubectl -n "$NAMESPACE" exec "$pg_pod" -- sh -c \
    "psql -Atqc \"$sql\" -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\""
}

check_restore_status() {
  [ -n "$BACKUP_DIR" ] || return 0
  local status_file="$BACKUP_DIR/restore-status.json"
  [ -s "$status_file" ] || return 0
  local status
  status="$(python3 - "$status_file" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print("unknown")
else:
    print(data.get("status", "unknown"))
PY
)"
  if [ "$status" != "complete" ]; then
    local reasons
    reasons="$(python3 - "$status_file" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
    print("; ".join(data.get("incompleteReasons", [])))
except Exception:
    pass
PY
)"
    die "restore status is '$status'${reasons:+: $reasons}; full recovery is not verified"
  fi
}

verify_offline_data() {
  echo "== offline data verification =="
  check_restore_status

  echo "== virtual keys and budgets =="
  run_sql "SELECT count(*) || ' keys, budget_used_sum=' || COALESCE(sum(budget_used),0)::text FROM virtual_keys;"

  if [ -n "$BACKUP_DIR" ]; then
    if [ -s "$BACKUP_DIR/verify.json" ]; then
      echo "== compare with backup expectations =="
      local actual_count actual_sum
      actual_count="$(run_sql "SELECT count(*) FROM virtual_keys")"
      actual_sum="$(run_sql "SELECT COALESCE(sum(budget_used),0) FROM virtual_keys")"
      if ! python3 - "$BACKUP_DIR/verify.json" "$actual_count" "$actual_sum" <<'PY'
import json, sys

expected = json.load(open(sys.argv[1]))
actual_count = int(sys.argv[2])
actual_sum = float(sys.argv[3])
required = ("virtual_keys_count", "budget_used_sum")
missing = [key for key in required if key not in expected]
if missing:
    raise SystemExit(
        "backup expectations unverified: missing " + ", ".join(missing)
    )
if int(expected["virtual_keys_count"]) != actual_count:
    raise SystemExit(
        f"virtual_keys_count mismatch: expected {expected['virtual_keys_count']} got {actual_count}"
    )
if abs(float(expected["budget_used_sum"]) - actual_sum) > 0.001:
    raise SystemExit(
        f"budget_used_sum mismatch: expected {expected['budget_used_sum']} got {actual_sum}"
    )
print("backup expectations match")
PY
      then
        die "backup expectations did not verify"
      fi
    else
      die "backup expectations unverified: $BACKUP_DIR/verify.json is missing"
    fi
  else
    log "no backup directory provided; backup expectations not checked (unverified)"
  fi

  echo "== optional audit/trace tables =="
  run_sql "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() AND table_name IN ('audit_log','traces','request_traces') ORDER BY table_name;" || true
}

health_check() {
  if [ -n "${GATEWAY_URL:-}" ]; then
    python3 - "$GATEWAY_URL" <<'PY'
import json, sys, urllib.request
url = sys.argv[1]
with urllib.request.urlopen(url, timeout=10) as resp:
    body = json.loads(resp.read().decode())
    if resp.status != 200 or body.get("status") != "ok":
        raise SystemExit(f"unhealthy: {resp.status} {body}")
print("health ok:", url)
PY
    return 0
  fi

  local selector="app.kubernetes.io/instance=${RELEASE}"
  local deploy
  local deploy_out
  if ! deploy_out="$(kubectl -n "$NAMESPACE" get deploy \
    -l "${selector},app.kubernetes.io/component=gateway" \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover gateway Deployment: $deploy_out"
  fi
  deploy="$deploy_out"
  [ -n "$deploy" ] || die "gateway Deployment not found in $NAMESPACE"

  local replicas
  local replicas_out
  if ! replicas_out="$(kubectl -n "$NAMESPACE" get deploy "$deploy" \
    -o jsonpath='{.spec.replicas}' 2>&1)"; then
    die "failed to read gateway replica count: $replicas_out"
  fi
  replicas="$replicas_out"
  if [ "${replicas:-0}" = "0" ]; then
    die "gateway $deploy is intentionally scaled to 0; offline data checks passed but post-start application readiness is NOT verified. Scale the gateway up and rerun full verification (or use --offline for data-only checks)"
  fi

  if ! kubectl -n "$NAMESPACE" rollout status "deploy/$deploy" \
    --timeout="${VERIFY_READY_TIMEOUT:-120s}" >/dev/null; then
    die "gateway rollout $deploy did not become ready"
  fi

  local gw_pod
  local pod_out
  if ! pod_out="$(kubectl -n "$NAMESPACE" get pods \
    -l "${selector},app.kubernetes.io/component=gateway" \
    --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover gateway pod: $pod_out"
  fi
  gw_pod="$pod_out"
  [ -n "$gw_pod" ] || die "no running gateway pod found; application startup failed"

  if ! kubectl -n "$NAMESPACE" exec "$gw_pod" -- python -c \
    'import json,urllib.request; r=urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5); assert r.status==200 and json.loads(r.read()).get("status")=="ok"; print("health ok")'; then
    die "gateway pod $gw_pod failed /health check"
  fi
}

verify_offline_data

if [ "$OFFLINE_ONLY" = "1" ]; then
  log "offline data verification passed; gateway application readiness NOT verified (full recovery not established)"
  exit 0
fi

echo "== gateway readiness =="
health_check
log "full recovery verified"
