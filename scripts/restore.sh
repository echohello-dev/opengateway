#!/usr/bin/env bash
# Restore an OpenGateway backup into a clean environment (ADR-012).
#
# The backup directory must come from scripts/backup.sh. Restore target:
#   - Mode k8s: an installed release in a clean namespace (chart installed
#     with replicaCount=0 or gateway scaled down by this script).
#   - Mode direct: DATABASE_URL (and optionally REDIS_URL) pointing at an
#     empty database.
#
# Usage:
#   NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backup-... scripts/restore.sh
#
# For file KEK restore into Kubernetes, the PVC named by the release is
# populated by a short-lived helper pod using KUBECTL_RESTORE_IMAGE
# (default busybox:1.36).

set -euo pipefail

MODE="${MODE:-k8s}"
NAMESPACE="${NAMESPACE:-opengateway}"
RELEASE="${RELEASE:-opengateway}"
BACKUP_DIR="${BACKUP_DIR:-}"
CREDENTIAL_KEK_PATH="${CREDENTIAL_KEK_PATH:-/etc/opengateway/kek/credential-kek}"
KUBECTL_RESTORE_IMAGE="${KUBECTL_RESTORE_IMAGE:-busybox:1.36}"

log() { printf '[restore] %s\n' "$*" >&2; }
die() { printf '[restore] error: %s\n' "$*" >&2; exit 1; }

[ -n "$BACKUP_DIR" ] || die "BACKUP_DIR is required"
[ -d "$BACKUP_DIR" ] || die "BACKUP_DIR does not exist: $BACKUP_DIR"

restore_direct() {
  command -v psql >/dev/null || die "psql not found for MODE=direct"
  [ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL is required for MODE=direct"
  if [ -s "$BACKUP_DIR/postgres.sql" ]; then
    log "restoring Postgres directly"
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$BACKUP_DIR/postgres.sql" >/dev/null
  fi
  if [ -s "$BACKUP_DIR/credential-kek" ] && [ -n "${CREDENTIAL_KEK_FILE:-}" ]; then
    install -m 600 "$BACKUP_DIR/credential-kek" "$CREDENTIAL_KEK_FILE"
    log "restored credential KEK file to $CREDENTIAL_KEK_FILE"
  fi
}

restore_secret_k8s() {
  [ -s "$BACKUP_DIR/secrets.json" ] || { log "no secrets.json in backup"; return 0; }
  log "restoring gateway Secret into namespace $NAMESPACE"
  python3 - "$BACKUP_DIR/secrets.json" "$NAMESPACE" <<'PY' | kubectl apply -f - >/dev/null
import json, sys
obj = json.load(open(sys.argv[1]))
obj.setdefault("metadata", {})["namespace"] = sys.argv[2]
for key in ("resourceVersion", "uid", "creationTimestamp", "managedFields", "selfLink"):
    obj["metadata"].pop(key, None)
obj.pop("status", None)
json.dump(obj, sys.stdout)
PY
}

restore_kek_file_k8s() {
  local kek_file="$BACKUP_DIR/credential-kek"
  [ -s "$kek_file" ] || { log "no credential-kek file in backup; skipping file KEK restore"; return 0; }
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local deploy
  deploy="$(kubectl -n "$NAMESPACE" get deploy -l "${selector},app.kubernetes.io/component=gateway" -o jsonpath='{.items[0].metadata.name}')"
  [ -n "$deploy" ] || die "gateway Deployment not found in $NAMESPACE"
  local pvc
  pvc="$(kubectl -n "$NAMESPACE" get deploy "$deploy" -o jsonpath='{.spec.template.spec.volumes[?(@.name=="kek")].persistentVolumeClaim.claimName}')"
  [ -n "$pvc" ] || die "gateway Deployment has no kek PVC volume; set CREDENTIAL_KEK_PATH for KMS or restore manually"
  local pod="og-kek-restore"
  local mount_dir
  mount_dir="$(dirname "$CREDENTIAL_KEK_PATH")"
  log "restoring credential KEK into PVC $pvc via $pod"
  kubectl -n "$NAMESPACE" delete pod "$pod" --ignore-not-found --wait=true >/dev/null
  cat <<EOF | kubectl apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: $pod
  namespace: $NAMESPACE
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: restore
      image: $KUBECTL_RESTORE_IMAGE
      command: ["sh", "-c", "sleep 300"]
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: ["ALL"]}
      volumeMounts:
        - name: kek
          mountPath: $mount_dir
  volumes:
    - name: kek
      persistentVolumeClaim:
        claimName: $pvc
EOF
  kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$pod" --timeout=60s >/dev/null
  kubectl -n "$NAMESPACE" exec -i "$pod" -- sh -c "mkdir -p '$mount_dir' && cat > '$CREDENTIAL_KEK_PATH' && chmod 600 '$CREDENTIAL_KEK_PATH'" < "$kek_file"
  kubectl -n "$NAMESPACE" delete pod "$pod" --wait=false >/dev/null
}

restore_k8s() {
  command -v kubectl >/dev/null || die "kubectl not found"
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local deploy
  deploy="$(kubectl -n "$NAMESPACE" get deploy -l "${selector},app.kubernetes.io/component=gateway" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  local scaled_down=0
  if [ -n "$deploy" ]; then
    local replicas
    replicas="$(kubectl -n "$NAMESPACE" get deploy "$deploy" -o jsonpath='{.spec.replicas}')"
    if [ "${replicas:-0}" != "0" ]; then
      log "scaling gateway $deploy to 0 during restore"
      kubectl -n "$NAMESPACE" scale deploy "$deploy" --replicas=0 >/dev/null
      scaled_down=1
    fi
  fi

  restore_secret_k8s

  local pg_pod
  pg_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=postgres" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -n "$pg_pod" ] && [ -s "$BACKUP_DIR/postgres.sql" ]; then
    log "waiting for Postgres pod $pg_pod and restoring dump"
    kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$pg_pod" --timeout=180s >/dev/null
    kubectl -n "$NAMESPACE" exec -i "$pg_pod" -- sh -c \
      'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$BACKUP_DIR/postgres.sql" >/dev/null
  elif [ -s "$BACKUP_DIR/postgres.sql" ] && [ -n "${DATABASE_URL:-}" ]; then
    command -v psql >/dev/null || die "psql not found for external Postgres restore"
    log "restoring external Postgres from DATABASE_URL"
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$BACKUP_DIR/postgres.sql" >/dev/null
  else
    log "no Postgres dump/$pg_pod; skipping Postgres restore"
  fi

  local redis_pod
  redis_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [ -n "$redis_pod" ] && [ -s "$BACKUP_DIR/redis-data.tar" ]; then
    log "restoring Redis /data archive into pod $redis_pod"
    kubectl -n "$NAMESPACE" scale deploy "$(kubectl -n "$NAMESPACE" get deploy -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}')" --replicas=0 >/dev/null
    kubectl -n "$NAMESPACE" wait --for=delete "pod/$redis_pod" --timeout=120s >/dev/null 2>&1 || true
    local redis_deploy
    redis_deploy="$(kubectl -n "$NAMESPACE" get deploy -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}')"
    kubectl -n "$NAMESPACE" scale deploy "$redis_deploy" --replicas=1 >/dev/null
    kubectl -n "$NAMESPACE" rollout status "deploy/$redis_deploy" --timeout=180s >/dev/null
    redis_pod="$(kubectl -n "$NAMESPACE" get pods -l "${selector},app.kubernetes.io/component=redis" -o jsonpath='{.items[0].metadata.name}')"
    kubectl -n "$NAMESPACE" exec -i "$redis_pod" -- sh -c 'tar -C /data -xf -' < "$BACKUP_DIR/redis-data.tar"
    kubectl -n "$NAMESPACE" exec "$redis_pod" -- redis-cli SHUTDOWN NOSAVE >/dev/null 2>&1 || true
    kubectl -n "$NAMESPACE" scale deploy "$redis_deploy" --replicas=1 >/dev/null
    kubectl -n "$NAMESPACE" rollout status "deploy/$redis_deploy" --timeout=180s >/dev/null
  elif [ -s "$BACKUP_DIR/redis.rdb" ] && [ -n "${REDIS_URL:-}" ]; then
    log "restoring external Redis from RDB using redis-cli (requires Redis restart/provider restore)"
    command -v redis-cli >/dev/null || die "redis-cli not found"
    redis-cli -u "$REDIS_URL" FLUSHALL >/dev/null
    log "external Redis RDB restore is provider-specific; use redis-cli --pipe or managed restore"
  else
    log "no Redis archive; skipping Redis restore (rate-limit state is ephemeral)"
  fi

  case "${KEK_MODE:-file}" in
    file) restore_kek_file_k8s ;;
    kms)  log "KMS KEK metadata: $(cat "$BACKUP_DIR/kek-kms.json" 2>/dev/null || echo 'missing')"; log "ensure the same KMS key is accessible in this account/region; no key material is exported" ;;
    *) die "unsupported KEK_MODE=$KEK_MODE" ;;
  esac

  if [ -n "$deploy" ] && [ "$scaled_down" = "1" ]; then
    log "restored; leaving $deploy scaled to 0. Run scripts/verify-restore.sh, then scale backup to desired replicas."
  fi
}

if [ "$MODE" = "direct" ]; then
  restore_direct
else
  restore_k8s
fi

log "restore complete; run scripts/verify-restore.sh against the restored release"
