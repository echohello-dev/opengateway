#!/usr/bin/env bash
# End-to-end chart rehearsal on a throwaway kind cluster: install, helm test,
# upgrade, then a real backup and restore into a clean namespace.
#
# Creates its own cluster with a private KUBECONFIG and deletes only that
# cluster on exit. Uses throwaway keys and never calls a provider.
#
# Usage:
#   docker build --platform linux/amd64 --provenance=false -t opengateway:mojo .
#   scripts/kind-smoke.sh
#
# Environment:
#   KEEP_CLUSTER=1  leave the cluster and work directory behind for debugging
#   SMOKE_PORT      local port-forward port (default 18479)

set -euo pipefail

cd "$(dirname "$0")/.."

IMAGE="opengateway:mojo"
PORT="${SMOKE_PORT:-18479}"
CHART="helm/opengateway"
VALUES="$CHART/values-kind.yaml"
CLUSTER="og-smoke-$$-$RANDOM"
WORK="$(mktemp -d)"
export KUBECONFIG="$WORK/kubeconfig"
PF_PID=""
CREATED=0

log() { printf '[smoke] %s\n' "$*" >&2; }
die() { printf '[smoke] error: %s\n' "$*" >&2; exit 1; }

cleanup() {
  local rc=$?
  [ -z "$PF_PID" ] || kill "$PF_PID" 2>/dev/null || true
  if [ "$rc" -ne 0 ] && [ "$CREATED" = "1" ]; then
    kubectl get pods,jobs,pvc -A >&2 || true
    kubectl get events -A --field-selector type=Warning >&2 || true
  fi
  if [ "${KEEP_CLUSTER:-0}" = "1" ]; then
    log "kept cluster $CLUSTER, KUBECONFIG=$KUBECONFIG"
  else
    [ "$CREATED" != "1" ] || kind delete cluster --name "$CLUSTER" >&2 || true
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

for tool in docker kind kubectl helm openssl python3; do
  command -v "$tool" >/dev/null || die "$tool not found"
done
docker image inspect "$IMAGE" >/dev/null 2>&1 || die "build $IMAGE first (see the header)"

random_key() { openssl rand -hex 32; }

chart() { # chart <install|upgrade> <namespace> [helm args...]
  local verb="$1" ns="$2"
  shift 2
  helm "$verb" og "$CHART" -n "$ns" -f "$VALUES" "$@" >/dev/null
}

psql_exec() {
  kubectl -n "$1" exec og-opengateway-postgres-0 -- sh -c \
    "psql -v ON_ERROR_STOP=1 -Atq -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -c \"$2\""
}

redis_cli() {
  local ns="$1"
  shift
  kubectl -n "$ns" exec deploy/og-opengateway-redis -- redis-cli "$@"
}

kek_digest() {
  kubectl -n "$1" exec deploy/og-opengateway -c gateway -- \
    sha256sum /etc/opengateway/kek/credential-kek | cut -d' ' -f1
}

start_port_forward() {
  kubectl -n "$1" port-forward svc/og-opengateway "$PORT:8080" >"$WORK/port-forward.log" 2>&1 &
  PF_PID=$!
  for _ in $(seq 1 30); do
    grep -q '^Forwarding' "$WORK/port-forward.log" && return 0
    kill -0 "$PF_PID" 2>/dev/null || break
    sleep 1
  done
  die "port-forward failed: $(cat "$WORK/port-forward.log")"
}

stop_port_forward() {
  kill "$PF_PID" 2>/dev/null || true
  wait "$PF_PID" 2>/dev/null || true
  PF_PID=""
}

# api <key> <method> <path> [json body]; prints the response body.
api() {
  OG_KEY="$1" python3 - "$PORT" "${@:2}" <<'PY'
import os, sys, urllib.request

port, method, path, *body = sys.argv[1:]
request = urllib.request.Request(
    f"http://127.0.0.1:{port}{path}",
    data=body[0].encode() if body else None,
    method=method,
    headers={
        "Authorization": "Bearer " + os.environ["OG_KEY"],
        "Content-Type": "application/json",
    },
)
with urllib.request.urlopen(request, timeout=20) as response:
    print(response.read().decode())
PY
}

json_field() {
  python3 -c 'import json,sys
value = json.load(sys.stdin)
for part in sys.argv[1].split("."):
    value = value[part]
print(value)' "$1"
}

log "creating kind cluster $CLUSTER"
CREATED=1
kind create cluster --name "$CLUSTER" --wait 180s >&2

# `kind load` silently imports nothing when the image platform differs from
# the node's (amd64 image on Apple Silicon), so import the amd64 image directly.
log "loading $IMAGE"
if [ "$(docker version --format '{{.Server.Arch}}')" = "amd64" ]; then
  kind load docker-image "$IMAGE" --name "$CLUSTER" >&2
else
  docker save --platform linux/amd64 "$IMAGE" |
    docker exec -i "$CLUSTER-control-plane" \
      ctr -n k8s.io images import --platform linux/amd64 - >&2
fi

ROOT_KEY="$(random_key)"

log "install"
chart install source --create-namespace --set "secrets.masterKey=$ROOT_KEY" --wait --timeout 6m
helm test og -n source >&2

log "creating the credential KEK"
kubectl -n source run kek-init --rm -i --restart=Never --image=busybox:1.36 --overrides='{
  "spec": {
    "automountServiceAccountToken": false,
    "securityContext": {"runAsNonRoot": true, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000},
    "containers": [{
      "name": "kek-init",
      "image": "busybox:1.36",
      "command": ["sh", "-c", "umask 077; test -e /kek/credential-kek || head -c 32 /dev/urandom | base64 > /kek/credential-kek"],
      "volumeMounts": [{"name": "kek", "mountPath": "/kek"}]
    }],
    "volumes": [{"name": "kek", "persistentVolumeClaim": {"claimName": "og-opengateway-kek"}}]
  }
}' >&2
kek_mode="$(kubectl -n source exec deploy/og-opengateway -c gateway -- stat -c %a /etc/opengateway/kek/credential-kek)"
[ "$kek_mode" = "600" ] || die "KEK file mode is $kek_mode, expected 600"

log "seeding data"
start_port_forward source
workspace_id="$(api "$ROOT_KEY" POST /admin/v1/workspaces '{"name":"smoke","slug":"smoke"}' |
  json_field workspace.id)"
workspace_key="$(api "$ROOT_KEY" POST "/admin/v1/workspaces/$workspace_id/keys" '{"name":"smoke"}' |
  json_field key.secret)"
api "$workspace_key" GET /v1/models >/dev/null
stop_port_forward
psql_exec source "INSERT INTO virtual_keys (key_id, key_hash, name, budget_used) VALUES ('smoke_a', 'hash_a', 'a', 1.25), ('smoke_b', 'hash_b', 'b', 2.5)"
redis_cli source SET smoke:marker survived >/dev/null

log "upgrade"
chart upgrade source --set "secrets.masterKey=$ROOT_KEY" --set gateway.logLevel=DEBUG --wait --timeout 6m
helm test og -n source >&2
[ "$(psql_exec source 'SELECT count(*) FROM virtual_keys')" = "2" ] || die "upgrade lost rows"

log "backup"
NAMESPACE=source RELEASE=og BACKUP_DIR="$WORK/backup" scripts/backup.sh

# A different root key here proves the restore brings back the original Secret.
log "restore into a clean namespace"
chart install restore --create-namespace --set "secrets.masterKey=$(random_key)" \
  --set replicaCount=0 --set migrations.mode=manual
kubectl -n restore rollout status statefulset/og-opengateway-postgres --timeout=180s >&2
kubectl -n restore rollout status deploy/og-opengateway-redis --timeout=180s >&2
NAMESPACE=restore RELEASE=og BACKUP_DIR="$WORK/backup" scripts/restore.sh
NAMESPACE=restore RELEASE=og scripts/verify-restore.sh --offline "$WORK/backup"

kubectl -n restore scale deploy/og-opengateway --replicas=1 >/dev/null
NAMESPACE=restore RELEASE=og scripts/verify-restore.sh "$WORK/backup"

[ "$(kek_digest restore)" = "$(openssl dgst -sha256 -r "$WORK/backup/credential-kek" | cut -d' ' -f1)" ] ||
  die "restored KEK differs from the backup"
[ "$(redis_cli restore GET smoke:marker)" = "survived" ] || die "Redis data was not restored"
start_port_forward restore
api "$ROOT_KEY" GET /admin/v1/workspaces | grep -q "$workspace_id" || die "workspace was not restored"
api "$workspace_key" GET /v1/models >/dev/null || die "restored workspace key was rejected"
stop_port_forward
helm test og -n restore >&2

log "PASS"
