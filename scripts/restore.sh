#!/usr/bin/env bash
# Restore an OpenGateway backup into a clean environment (ADR-012).
#
# The backup directory must come from scripts/backup.sh. Restore target:
#   - Mode k8s: an installed release in a clean namespace (chart installed
#     with replicaCount=0 or gateway scaled down by this script).
#   - Mode direct: DATABASE_URL (and optionally REDIS_URL) pointing at an
#     empty database.
#
# External Redis RDB restore never flushes a target. Set:
#   - REDIS_RESTORE_MODE=import with REDIS_RESTORE_IMPORT_CMD and a fresh,
#     empty Redis target (the command imports BACKUP_REDIS_RDB into
#     REDIS_URL; the script verifies the resulting key count), or
#   - REDIS_RESTORE_MODE=skip to explicitly leave Redis untouched and record
#     an incomplete restore (exit status 3).
#
# Usage:
#   NAMESPACE=opengateway RELEASE=og BACKUP_DIR=./backup-... scripts/restore.sh
#
# For file KEK restore into Kubernetes, the PVC named by the release is
# populated by a short-lived helper pod using KUBECTL_RESTORE_IMAGE
# (default busybox:1.36). Bundled Redis is restored offline through a
# temporary Job that mounts the data PVC after the Redis Deployment has
# been scaled to zero and all Redis pods have terminated.

set -euo pipefail

MODE="${MODE:-k8s}"
NAMESPACE="${NAMESPACE:-opengateway}"
RELEASE="${RELEASE:-opengateway}"
BACKUP_DIR="${BACKUP_DIR:-}"
CREDENTIAL_KEK_PATH="${CREDENTIAL_KEK_PATH:-/etc/opengateway/kek/credential-kek}"
KUBECTL_RESTORE_IMAGE="${KUBECTL_RESTORE_IMAGE:-busybox:1.36}"
RESTORE_TIMEOUT="${RESTORE_TIMEOUT:-180}"

log() { printf '[restore] %s\n' "$*" >&2; }
die() { printf '[restore] error: %s\n' "$*" >&2; exit 1; }

[ -n "$BACKUP_DIR" ] || die "BACKUP_DIR is required"
[ -d "$BACKUP_DIR" ] || die "BACKUP_DIR does not exist: $BACKUP_DIR"

STATUS_POSTGRES="not-present"
STATUS_REDIS="not-present"
STATUS_KEK="not-present"
INCOMPLETE_REASONS=""
EXT_REDIS_MODE=""
EXT_REDIS_EXPECTED=""
REDIS_K8S=0
REDIS_DEPLOY=""
REDIS_PVC=""
REDIS_EXPECTED=""
PG_TARGET=""
PG_POD=""
DEPLOY=""

mark_incomplete() {
  if [ -n "$INCOMPLETE_REASONS" ]; then
    INCOMPLETE_REASONS="$INCOMPLETE_REASONS; $1"
  else
    INCOMPLETE_REASONS="$1"
  fi
}

write_status() {
  local overall="$1"
  python3 - "$BACKUP_DIR/restore-status.json" "$overall" "$STATUS_POSTGRES" "$STATUS_REDIS" "$STATUS_KEK" "$INCOMPLETE_REASONS" <<'PY'
import json, sys

path, overall, postgres, redis, kek, reasons = sys.argv[1:]
json.dump(
    {
        "status": overall,
        "components": {
            "postgres": postgres,
            "redis": redis,
            "kek": kek,
        },
        "incompleteReasons": [item for item in reasons.split("; ") if item],
    },
    open(path, "w"),
    indent=2,
)
PY
}

finish_restore() {
  if [ -n "$INCOMPLETE_REASONS" ]; then
    write_status incomplete
    log "restore INCOMPLETE: $INCOMPLETE_REASONS"
    log "full recovery is not established; complete the missing component recovery and re-run verification"
    exit 3
  fi
  write_status complete
  log "restore complete; run scripts/verify-restore.sh against the restored release"
}

expected_redis_keys() {
  if [ -n "${REDIS_EXPECTED_KEYS:-}" ]; then
    printf '%s\n' "$REDIS_EXPECTED_KEYS"
    return 0
  fi
  python3 - "$BACKUP_DIR/redis-verify.json" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    raise SystemExit(0)
value = data.get("redis_keys_count")
if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
    print(value)
PY
}

preflight_external_redis() {
  [ -s "$BACKUP_DIR/redis.rdb" ] || return 0
  local mode="${REDIS_RESTORE_MODE:-}"
  if [ -z "$mode" ]; then
    if [ -n "${REDIS_RESTORE_IMPORT_CMD:-}" ]; then
      mode="import"
    else
      mode="unsupported"
    fi
  fi
  case "$mode" in
    skip)
      EXT_REDIS_MODE="skip"
      log "REDIS_RESTORE_MODE=skip: external Redis will be left untouched (restore will be incomplete)"
      return 0
      ;;
    import | unsupported) ;;
    *) die "unsupported REDIS_RESTORE_MODE=$mode (expected import or skip)" ;;
  esac
  if [ "$mode" = "unsupported" ]; then
    die "cannot restore external Redis RDB safely: set REDIS_RESTORE_MODE=import with REDIS_RESTORE_IMPORT_CMD on a fresh target, or REDIS_RESTORE_MODE=skip for an explicit incomplete restore"
  fi
  [ -n "${REDIS_URL:-}" ] || die "REDIS_URL is required to restore external Redis RDB"
  command -v redis-cli >/dev/null || die "redis-cli not found for external Redis restore"
  [ -n "${REDIS_RESTORE_IMPORT_CMD:-}" ] || die "REDIS_RESTORE_IMPORT_CMD is required for REDIS_RESTORE_MODE=import"
  local expected
  expected="$(expected_redis_keys)"
  case "$expected" in
    '' | *[!0-9]*)
      die "cannot verify external Redis import: backup has no redis_keys_count expectation; set REDIS_EXPECTED_KEYS"
      ;;
  esac
  local keyspace
  if ! keyspace="$(redis-cli -u "$REDIS_URL" INFO keyspace 2>&1 | tr -d '\r')"; then
    die "cannot reach external Redis target: $keyspace"
  fi
  if printf '%s\n' "$keyspace" | grep -Eq '^(ERR|NOAUTH|NOPERM|LOADING|MASTERDOWN)|^\(error\)'; then
    die "cannot inspect external Redis keyspace: $keyspace"
  fi
  if printf '%s\n' "$keyspace" | grep -Eq '^db[0-9]+:keys=[1-9]'; then
    die "external Redis target is not fresh (existing keys found); refusing destructive restore. Use a fresh instance or provider-managed restore"
  fi
  local dbsize
  if ! dbsize="$(redis-cli -u "$REDIS_URL" DBSIZE 2>&1 | tr -d '\r\n')"; then
    die "cannot query external Redis target: $dbsize"
  fi
  case "$dbsize" in
    '' | *[!0-9]*) die "unexpected DBSIZE from external Redis target: $dbsize" ;;
  esac
  if [ "$dbsize" != "0" ]; then
    die "external Redis target is not fresh (DBSIZE=$dbsize); refusing destructive restore"
  fi
  EXT_REDIS_MODE="import"
  EXT_REDIS_EXPECTED="$expected"
}

restore_external_redis() {
  [ -s "$BACKUP_DIR/redis.rdb" ] || return 0
  case "${EXT_REDIS_MODE:-}" in
    skip)
      STATUS_REDIS="skipped-incomplete"
      mark_incomplete "external Redis RDB was not imported (REDIS_RESTORE_MODE=skip)"
      log "external Redis left untouched; restore is incomplete"
      ;;
    import)
      log "importing external Redis RDB into fresh target via configured importer"
      if ! REDIS_URL="$REDIS_URL" BACKUP_REDIS_RDB="$BACKUP_DIR/redis.rdb" \
        sh -c "$REDIS_RESTORE_IMPORT_CMD"; then
        STATUS_REDIS="import-failed"
        mark_incomplete "external Redis import command failed"
        write_status incomplete
        die "external Redis import failed; target recovery may be incomplete"
      fi
      local actual
      if ! actual="$(redis-cli -u "$REDIS_URL" DBSIZE 2>&1 | tr -d '\r\n')"; then
        STATUS_REDIS="verification-failed"
        mark_incomplete "external Redis verification query failed"
        write_status incomplete
        die "failed to verify external Redis import: $actual"
      fi
      case "$actual" in
        '' | *[!0-9]*)
          STATUS_REDIS="verification-failed"
          mark_incomplete "external Redis verification returned invalid DBSIZE"
          write_status incomplete
          die "external Redis import verification failed: unexpected DBSIZE '$actual'"
          ;;
      esac
      if [ "$actual" != "$EXT_REDIS_EXPECTED" ]; then
        STATUS_REDIS="verification-failed"
        mark_incomplete "external Redis import key count mismatch"
        write_status incomplete
        die "external Redis import verification failed: expected $EXT_REDIS_EXPECTED keys, got $actual"
      fi
      local pong
      if ! pong="$(redis-cli -u "$REDIS_URL" PING 2>&1 | tr -d '\r\n')"; then
        STATUS_REDIS="verification-failed"
        mark_incomplete "external Redis PING failed after import"
        write_status incomplete
        die "external Redis PING failed after import: $pong"
      fi
      if [ "$pong" != "PONG" ]; then
        STATUS_REDIS="verification-failed"
        mark_incomplete "external Redis PING returned unexpected response"
        write_status incomplete
        die "external Redis PING failed after import: $pong"
      fi
      STATUS_REDIS="restored"
      log "external Redis import verified ($actual keys)"
      ;;
    *)
      die "internal error: external Redis restore was not preflighted"
      ;;
  esac
}

preflight_direct() {
  command -v psql >/dev/null || die "psql not found for MODE=direct"
  [ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL is required for MODE=direct"
  preflight_external_redis
}

restore_direct() {
  if [ -s "$BACKUP_DIR/postgres.sql" ]; then
    log "restoring Postgres directly in a single transaction"
    psql "$DATABASE_URL" --single-transaction -v ON_ERROR_STOP=1 \
      -f "$BACKUP_DIR/postgres.sql" >/dev/null
    STATUS_POSTGRES="restored"
  fi
  if [ -s "$BACKUP_DIR/credential-kek" ] && [ -n "${CREDENTIAL_KEK_FILE:-}" ]; then
    install -m 600 "$BACKUP_DIR/credential-kek" "$CREDENTIAL_KEK_FILE"
    STATUS_KEK="restored"
    log "restored credential KEK file to $CREDENTIAL_KEK_FILE"
  elif [ -s "$BACKUP_DIR/credential-kek" ]; then
    STATUS_KEK="skipped"
    log "credential-kek present but CREDENTIAL_KEK_FILE unset; skipping file KEK restore"
  fi
  restore_external_redis
  finish_restore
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
  STATUS_KEK="restored"
}

wait_for_redis_pods_gone() {
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local deadline=$((SECONDS + RESTORE_TIMEOUT))
  while :; do
    local pods_out
    if ! pods_out="$(kubectl -n "$NAMESPACE" get pods \
      -l "${selector},app.kubernetes.io/component=redis" -o name 2>&1)"; then
      die "failed to check Redis pod termination: $pods_out"
    fi
    if [ -z "$pods_out" ]; then
      return 0
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      die "Redis pods did not terminate within ${RESTORE_TIMEOUT}s: $pods_out"
    fi
    sleep 1
  done
}

redis_security_field() {
  kubectl -n "$NAMESPACE" get deploy "$REDIS_DEPLOY" \
    -o jsonpath="{.spec.template.spec.securityContext.$1}"
}

verify_redis_loaded() {
  local pod="$1"
  local expected="$2"
  local pong actual
  if ! pong="$(kubectl -n "$NAMESPACE" exec "$pod" -- redis-cli PING 2>&1 | tr -d '\r\n')"; then
    die "Redis load verification failed: PING failed: $pong"
  fi
  if [ "$pong" != "PONG" ]; then
    die "Redis load verification failed: unexpected PING response '$pong'"
  fi
  if ! actual="$(kubectl -n "$NAMESPACE" exec "$pod" -- redis-cli DBSIZE 2>&1 | tr -d '\r\n')"; then
    die "Redis load verification failed: DBSIZE failed: $actual"
  fi
  case "$actual" in
    '' | *[!0-9]*) die "Redis load verification failed: unexpected DBSIZE '$actual'" ;;
  esac
  if [ "$actual" != "$expected" ]; then
    die "Redis load verification failed: expected $expected keys, got $actual"
  fi
  log "Redis load verified: $actual keys"
}

restore_redis_k8s_offline() {
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local job="og-redis-restore"
  local expected="$REDIS_EXPECTED"

  log "scaling Redis Deployment $REDIS_DEPLOY to 0 for offline volume restore"
  kubectl -n "$NAMESPACE" scale deploy "$REDIS_DEPLOY" --replicas=0 >/dev/null
  wait_for_redis_pods_gone

  # Run as the Redis Deployment's user so the Job can replace Redis-owned files.
  local redis_uid redis_gid redis_fsgroup
  redis_uid="$(redis_security_field runAsUser)"
  redis_gid="$(redis_security_field runAsGroup)"
  redis_fsgroup="$(redis_security_field fsGroup)"

  kubectl -n "$NAMESPACE" delete job "$job" --ignore-not-found --wait=true >/dev/null
  log "creating temporary Redis restore Job $job on PVC $REDIS_PVC"
  cat <<EOF | kubectl apply -f - >/dev/null
apiVersion: batch/v1
kind: Job
metadata:
  name: $job
  namespace: $NAMESPACE
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 300
  template:
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: ${redis_uid:-999}
        runAsGroup: ${redis_gid:-999}
        fsGroup: ${redis_fsgroup:-999}
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: restore
          image: $KUBECTL_RESTORE_IMAGE
          command:
            - sh
            - -c
            - |
              set -eu
              while [ ! -f /work/result ]; do sleep 1; done
              test "\$(cat /work/result)" = "ok"
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: ["ALL"]}
          volumeMounts:
            - name: data
              mountPath: /data
            - name: work
              mountPath: /work
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: $REDIS_PVC
        - name: work
          emptyDir: {}
EOF

  local deadline=$((SECONDS + RESTORE_TIMEOUT))
  local job_pod=""
  while [ -z "$job_pod" ]; do
    local pod_out
    if ! pod_out="$(kubectl -n "$NAMESPACE" get pods -l "job-name=$job" \
      -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
      die "failed to discover Redis restore Job pod: $pod_out"
    fi
    if [ -n "$pod_out" ]; then
      job_pod="$pod_out"
      break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      kubectl -n "$NAMESPACE" logs "job/$job" >&2 2>/dev/null || true
      kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null 2>&1 || true
      mark_incomplete "Redis restore Job pod was not created"
      write_status incomplete
      die "Redis restore Job pod was not created; volume may still be attached"
    fi
    sleep 1
  done

  if ! kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$job_pod" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null 2>&1; then
    kubectl -n "$NAMESPACE" logs "job/$job" >&2 2>/dev/null || true
    kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null 2>&1 || true
    mark_incomplete "Redis restore Job failed to start or mount PVC"
    write_status incomplete
    die "Redis restore Job failed to start or mount PVC $REDIS_PVC"
  fi

  log "cleaning offline volume and extracting redis-data.tar via Job $job"
  if ! kubectl -n "$NAMESPACE" exec -i "$job_pod" -- sh -c '
    set -eu
    find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    if tar -C /data -xf -; then
      printf ok > /work/result
    else
      rc=$?
      printf fail > /work/result
      exit "$rc"
    fi
  ' < "$BACKUP_DIR/redis-data.tar"; then
    kubectl -n "$NAMESPACE" exec "$job_pod" -- sh -c 'printf fail > /work/result' \
      >/dev/null 2>&1 || true
    kubectl -n "$NAMESPACE" logs "job/$job" >&2 2>/dev/null || true
    kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null 2>&1 || true
    mark_incomplete "Redis restore Job extraction failed"
    write_status incomplete
    die "Redis restore Job extraction failed; Redis remains scaled down"
  fi
  if ! kubectl -n "$NAMESPACE" wait --for=condition=complete "job/$job" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null 2>&1; then
    kubectl -n "$NAMESPACE" logs "job/$job" >&2 2>/dev/null || true
    kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null 2>&1 || true
    mark_incomplete "Redis restore Job did not complete"
    write_status incomplete
    die "Redis restore Job did not complete successfully; Redis remains scaled down"
  fi
  kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null

  log "starting Redis Deployment $REDIS_DEPLOY and verifying restored data load"
  kubectl -n "$NAMESPACE" scale deploy "$REDIS_DEPLOY" --replicas=1 >/dev/null
  kubectl -n "$NAMESPACE" rollout status "deploy/$REDIS_DEPLOY" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null
  local redis_pod
  if ! redis_pod="$(kubectl -n "$NAMESPACE" get pods \
    -l "${selector},app.kubernetes.io/component=redis" \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover Redis pod after restore: $redis_pod"
  fi
  [ -n "$redis_pod" ] || die "no Redis pod found after restore"
  kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$redis_pod" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null
  verify_redis_loaded "$redis_pod" "$expected"

  log "restarting Redis Deployment $REDIS_DEPLOY to verify the restored volume reloads"
  kubectl -n "$NAMESPACE" rollout restart "deploy/$REDIS_DEPLOY" >/dev/null
  kubectl -n "$NAMESPACE" rollout status "deploy/$REDIS_DEPLOY" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null
  if ! redis_pod="$(kubectl -n "$NAMESPACE" get pods \
    -l "${selector},app.kubernetes.io/component=redis" \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover Redis pod after restart: $redis_pod"
  fi
  [ -n "$redis_pod" ] || die "no Redis pod found after restart"
  kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$redis_pod" \
    --timeout="${RESTORE_TIMEOUT}s" >/dev/null
  verify_redis_loaded "$redis_pod" "$expected"
  STATUS_REDIS="restored"
}

preflight_k8s() {
  command -v kubectl >/dev/null || die "kubectl not found"
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local out
  if ! out="$(kubectl -n "$NAMESPACE" get deploy \
    -l "${selector},app.kubernetes.io/component=gateway" \
    -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
    die "failed to discover gateway Deployment: $out"
  fi
  DEPLOY="$out"

  if [ -s "$BACKUP_DIR/postgres.sql" ]; then
    local pg_out
    if ! pg_out="$(kubectl -n "$NAMESPACE" get pods \
      -l "${selector},app.kubernetes.io/component=postgres" \
      -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
      die "failed to discover Postgres pod: $pg_out"
    fi
    if [ -n "$pg_out" ]; then
      PG_POD="$pg_out"
      PG_TARGET="bundled"
    elif [ -n "${DATABASE_URL:-}" ]; then
      command -v psql >/dev/null || die "psql not found for external Postgres restore"
      PG_TARGET="external"
    else
      die "backup contains postgres.sql but no bundled Postgres pod or external DATABASE_URL target was found"
    fi
  fi

  if [ -s "$BACKUP_DIR/redis-data.tar" ] && [ -s "$BACKUP_DIR/redis.rdb" ]; then
    die "backup contains both redis-data.tar and redis.rdb; refusing ambiguous Redis restore"
  fi
  if [ -s "$BACKUP_DIR/redis-data.tar" ]; then
    local redis_out
    if ! redis_out="$(kubectl -n "$NAMESPACE" get deploy \
      -l "${selector},app.kubernetes.io/component=redis" \
      -o jsonpath='{.items[0].metadata.name}' 2>&1)"; then
      die "failed to discover Redis Deployment: $redis_out"
    fi
    [ -n "$redis_out" ] || die "backup contains redis-data.tar but no bundled Redis Deployment was found in $NAMESPACE"
    local pvc_out
    if ! pvc_out="$(kubectl -n "$NAMESPACE" get deploy "$redis_out" \
      -o jsonpath='{.spec.template.spec.volumes[?(@.name=="data")].persistentVolumeClaim.claimName}' 2>&1)"; then
      die "failed to discover Redis PVC: $pvc_out"
    fi
    [ -n "$pvc_out" ] || die "bundled Redis Deployment $redis_out has no persistent data PVC; cannot restore offline volume"
    local expected
    expected="$(expected_redis_keys)"
    case "$expected" in
      '' | *[!0-9]*)
        die "cannot verify bundled Redis restore: backup has no redis_keys_count expectation; set REDIS_EXPECTED_KEYS"
        ;;
    esac
    REDIS_K8S=1
    REDIS_DEPLOY="$redis_out"
    REDIS_PVC="$pvc_out"
    REDIS_EXPECTED="$expected"
  elif [ -s "$BACKUP_DIR/redis.rdb" ]; then
    preflight_external_redis
  fi

  if [ "${KEK_MODE:-file}" = "file" ] && [ -s "$BACKUP_DIR/credential-kek" ]; then
    [ -n "$DEPLOY" ] || die "backup contains credential-kek but no gateway Deployment was found"
    local kek_pvc
    if ! kek_pvc="$(kubectl -n "$NAMESPACE" get deploy "$DEPLOY" \
      -o jsonpath='{.spec.template.spec.volumes[?(@.name=="kek")].persistentVolumeClaim.claimName}' 2>&1)"; then
      die "failed to discover KEK PVC: $kek_pvc"
    fi
    [ -n "$kek_pvc" ] || die "gateway Deployment has no kek PVC volume; set CREDENTIAL_KEK_PATH for KMS or restore manually"
  fi
}

restore_k8s() {
  local selector="app.kubernetes.io/instance=${RELEASE}"
  local deploy="$DEPLOY"
  local scaled_down=0
  if [ -n "$deploy" ]; then
    local replicas
    local replicas_out
    if ! replicas_out="$(kubectl -n "$NAMESPACE" get deploy "$deploy" \
      -o jsonpath='{.spec.replicas}' 2>&1)"; then
      die "failed to read gateway replica count: $replicas_out"
    fi
    replicas="$replicas_out"
    if [ "${replicas:-0}" != "0" ]; then
      log "scaling gateway $deploy to 0 during restore"
      kubectl -n "$NAMESPACE" scale deploy "$deploy" --replicas=0 >/dev/null
      scaled_down=1
    fi
  fi

  restore_secret_k8s

  if [ -s "$BACKUP_DIR/postgres.sql" ]; then
    case "$PG_TARGET" in
      bundled)
        log "waiting for Postgres pod $PG_POD and restoring dump in a single transaction"
        kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$PG_POD" --timeout=180s >/dev/null
        kubectl -n "$NAMESPACE" exec -i "$PG_POD" -- sh -c \
          'psql --single-transaction -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
          < "$BACKUP_DIR/postgres.sql" >/dev/null
        ;;
      external)
        log "restoring external Postgres from DATABASE_URL in a single transaction"
        psql "$DATABASE_URL" --single-transaction -v ON_ERROR_STOP=1 \
          -f "$BACKUP_DIR/postgres.sql" >/dev/null
        ;;
      *) die "internal error: Postgres restore was not preflighted" ;;
    esac
    STATUS_POSTGRES="restored"
  else
    log "no Postgres dump; skipping Postgres restore"
  fi

  if [ "$REDIS_K8S" = "1" ]; then
    restore_redis_k8s_offline
  elif [ -s "$BACKUP_DIR/redis.rdb" ]; then
    restore_external_redis
  else
    log "no Redis archive; skipping Redis restore (rate-limit state is ephemeral)"
  fi

  case "${KEK_MODE:-file}" in
    file) restore_kek_file_k8s ;;
    kms)
      log "KMS KEK metadata: $(cat "$BACKUP_DIR/kek-kms.json" 2>/dev/null || echo 'missing')"
      log "ensure the same KMS key is accessible in this account/region; no key material is exported"
      ;;
    *) die "unsupported KEK_MODE=$KEK_MODE" ;;
  esac

  if [ -n "$deploy" ] && [ "$scaled_down" = "1" ]; then
    log "gateway $deploy remains scaled to 0. Run scripts/verify-restore.sh --offline for data checks, then scale up and run full verification."
  fi
  finish_restore
}

if [ "$MODE" = "direct" ]; then
  preflight_direct
  restore_direct
else
  preflight_k8s
  restore_k8s
fi
