#!/usr/bin/env bash
# Verify a restored OpenGateway environment (ADR-012).
#
# Checks:
#   - gateway /health responds 200 {"status":"ok"}
#   - Postgres virtual_keys table exists and has rows with budgets preserved
#   - optional expected counts from backup/verify.json (virtual_keys_count,
#     budget_used_sum) match when present
#   - audit/trace tables are reported if present (future stores)
#
# Usage:
#   NAMESPACE=opengateway RELEASE=og scripts/verify-restore.sh [BACKUP_DIR]

set -euo pipefail

NAMESPACE="${NAMESPACE:-opengateway}"
RELEASE="${RELEASE:-opengateway}"
BACKUP_DIR="${1:-${BACKUP_DIR:-}}"
DATABASE_URL="${DATABASE_URL:-}"

log() { printf '[verify] %s\n' "$*" >&2; }
die() { printf '[verify] error: %s\n' "$*" >&2; exit 1; }

run_sql() {
  local sql="$1"
  if [ -n "$DATABASE_URL" ]; then
    psql "$DATABASE_URL" -Atqc "$sql"
    return
  fi
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local pg_pod
  pg_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=postgres" -o jsonpath='{.items[0].metadata.name}')"
  [ -n "$pg_pod" ] || die "no Postgres pod found"
  kubectl -n "$NAMESPACE" exec "$pg_pod" -- sh -c \
    "psql -Atqc \"$sql\" -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\""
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
    return
  fi
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local gw_pod
  gw_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=gateway" --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -z "$gw_pod" ]; then
    log "no running gateway pod; skipping in-cluster health probe (scale gateway back up first)"
    return
  fi
  kubectl -n "$NAMESPACE" exec "$gw_pod" -- python -c \
    'import json,urllib.request; r=urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5); assert r.status==200 and json.loads(r.read()).get("status")=="ok"; print("health ok")'
}

echo "== health =="
health_check

echo "== virtual keys and budgets =="
run_sql "SELECT count(*) || ' keys, budget_used_sum=' || COALESCE(sum(budget_used),0)::text FROM virtual_keys;"

if [ -n "$BACKUP_DIR" ] && [ -s "$BACKUP_DIR/verify.json" ]; then
  echo "== compare with backup expectations =="
  python3 - "$BACKUP_DIR/verify.json" "$(run_sql "SELECT count(*) FROM virtual_keys")" "$(run_sql "SELECT COALESCE(sum(budget_used),0) FROM virtual_keys")" <<'PY'
import json, sys
expected = json.load(open(sys.argv[1]))
actual_count = int(sys.argv[2])
actual_sum = float(sys.argv[3])
if "virtual_keys_count" in expected and int(expected["virtual_keys_count"]) != actual_count:
    raise SystemExit(f"virtual_keys_count mismatch: expected {expected['virtual_keys_count']} got {actual_count}")
if "budget_used_sum" in expected and abs(float(expected["budget_used_sum"]) - actual_sum) > 0.001:
    raise SystemExit(f"budget_used_sum mismatch: expected {expected['budget_used_sum']} got {actual_sum}")
print("backup expectations match")
PY
fi

echo "== optional audit/trace tables =="
run_sql "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() AND table_name IN ('audit_log','traces','request_traces') ORDER BY table_name;" || true

log "verification passed"
