from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _base_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["STUB_LOG"] = str(tmp_path / "stub.log")
    env["STUB_STATE"] = str(tmp_path / "state")
    Path(env["STUB_STATE"]).mkdir(parents=True, exist_ok=True)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _read_log(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    entries: list[list[str]] = []
    for line in path.read_text().splitlines():
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            entries.append([line])
        else:
            entries.append(parsed if isinstance(parsed, list) else [str(parsed)])
    return entries


def _install_kubectl_stub(bin_dir: Path) -> None:
    script = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
log_path = Path(os.environ["STUB_LOG"])
args = sys.argv[1:]
with log_path.open("a") as handle:
    handle.write(json.dumps(args) + "\n")


def read_state(name: str, default: str) -> str:
    path = state / name
    if path.exists():
        return path.read_text().strip()
    return default


def write_state(name: str, value: str) -> None:
    (state / name).write_text(value)


rest = list(args)
if rest[:1] == ["-n"]:
    if len(rest) < 2:
        raise SystemExit(2)
    rest = rest[2:]


def fail(message: str) -> None:
    sys.stderr.write(message + "\n")
    raise SystemExit(1)


def flag(name: str) -> bool:
    return os.environ.get(name) == "1"


if not rest:
    raise SystemExit(2)

cmd = rest[0]
joined = " ".join(rest)

if cmd == "get" and len(rest) >= 2 and rest[1] == "deploy":
    if "-l" in rest:
        label = rest[rest.index("-l") + 1]
        if "component=gateway" in label:
            if flag("FAIL_DEPLOY_DISCOVERY"):
                fail("gateway deploy discovery failed")
            print(read_state("gateway_deploy", "og-gateway"))
            raise SystemExit(0)
        if "component=redis" in label:
            if flag("FAIL_REDIS_DEPLOY_DISCOVERY"):
                fail("redis deploy discovery failed")
            print(read_state("redis_deploy", "og-redis"))
            raise SystemExit(0)
        print("")
        raise SystemExit(0)
    name = rest[2]
    if "volumes" in joined and 'name=="kek"' in joined:
        if flag("FAIL_KEK_PVC"):
            fail("kek pvc discovery failed")
        print(read_state("kek_pvc", "og-kek"))
        raise SystemExit(0)
    if "volumes" in joined and 'name=="data"' in joined:
        print(read_state("redis_pvc", "og-redis-data"))
        raise SystemExit(0)
    if ".spec.replicas" in joined:
        if name == "og-redis":
            print(read_state("redis_replicas", "1"))
        else:
            print(read_state("gateway_replicas", "1"))
        raise SystemExit(0)
    print("")
    raise SystemExit(0)

if cmd == "scale" and len(rest) >= 3 and rest[1] == "deploy":
    name = rest[2]
    replicas = "0"
    for item in rest:
        if item.startswith("--replicas="):
            replicas = item.split("=", 1)[1]
    if name == "og-redis":
        write_state("redis_replicas", replicas)
    else:
        write_state("gateway_replicas", replicas)
    raise SystemExit(0)

if cmd == "get" and len(rest) >= 2 and rest[1] == "pods":
    label = ""
    if "-l" in rest:
        label = rest[rest.index("-l") + 1]
    if "job-name=og-redis-restore" in label:
        if flag("FAIL_JOB_POD_DISCOVERY"):
            fail("job pod discovery failed")
        if flag("JOB_POD_MISSING") or read_state("job_exists", "0") != "1":
            print("")
            raise SystemExit(0)
        print("og-redis-restore-abc")
        raise SystemExit(0)
    if "component=postgres" in label:
        if flag("FAIL_PG_POD_DISCOVERY"):
            fail("postgres pod discovery failed")
        print(read_state("pg_pod", "og-postgres-0"))
        raise SystemExit(0)
    if "component=redis" in label:
        if flag("FAIL_REDIS_POD_DISCOVERY"):
            fail("redis pod discovery failed")
        replicas = read_state("redis_replicas", "1")
        if replicas == "0":
            print("")
        elif "-o" in rest and "name" in rest:
            print("pod/og-redis-0")
        else:
            print("og-redis-0")
        raise SystemExit(0)
    if "component=gateway" in label:
        if flag("FAIL_GATEWAY_POD_DISCOVERY") or flag("FAIL_POD_LOOKUP"):
            fail("gateway pod lookup failed")
        if flag("NO_GATEWAY_POD") or read_state("gateway_replicas", "1") == "0":
            print("")
        else:
            print("og-gateway-abc")
        raise SystemExit(0)
    print("")
    raise SystemExit(0)

if cmd == "apply":
    manifest = sys.stdin.read()
    (state / "last_apply.yaml").write_text(manifest)
    if "kind: Job" in manifest:
        write_state("job_exists", "1")
        write_state("job_created_redis_replicas", read_state("redis_replicas", "1"))
    raise SystemExit(0)

if cmd == "delete":
    if len(rest) >= 2 and rest[1] == "job":
        write_state("job_exists", "0")
    raise SystemExit(0)

if cmd == "wait":
    target = " ".join(rest)
    if "pod/og-redis-restore" in target:
        if flag("FAIL_JOB_READY"):
            fail("job pod not ready")
        raise SystemExit(0)
    if "job/og-redis-restore" in target:
        if flag("FAIL_JOB_COMPLETE"):
            fail("job not complete")
        raise SystemExit(0)
    if "pod/og-redis-0" in target:
        if flag("FAIL_REDIS_READY"):
            fail("redis pod not ready")
        raise SystemExit(0)
    raise SystemExit(0)

if cmd == "exec":
    tokens = rest[1:]
    pod = None
    command: list[str] = []
    interactive = False
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "-i":
            interactive = True
            idx += 1
            continue
        if token == "--":
            command = tokens[idx + 1 :]
            break
        if pod is None:
            pod = token
        idx += 1
    if pod and pod.startswith("og-redis-restore"):
        if flag("FAIL_JOB_EXEC"):
            fail("job exec failed")
        if any("find /data" in part for part in command):
            if flag("FAIL_EXTRACTION"):
                fail("tar extraction failed")
            data = sys.stdin.buffer.read() if interactive else b""
            (state / "extracted_archive.tar").write_bytes(data)
            write_state("extracted", "1")
        raise SystemExit(0)
    if pod and pod.startswith("og-redis-0"):
        if any("PING" in part for part in command):
            if flag("FAIL_REDIS_PING"):
                fail("redis ping failed")
            print("PONG")
            raise SystemExit(0)
        if any("DBSIZE" in part for part in command):
            if flag("FAIL_REDIS_DBSIZE"):
                fail("redis dbsize failed")
            dbsize = read_state("redis_dbsize", "4")
            restarts = int(read_state("redis_restarts", "0"))
            if flag("RESTART_LOADS_ZERO") and restarts > 0:
                dbsize = "0"
            print(dbsize)
            raise SystemExit(0)
        raise SystemExit(0)
    if pod and pod.startswith("og-postgres"):
        command_str = " ".join(command)
        if "psql" in command_str:
            if flag("FAIL_RESTORE_SQL") and "--single-transaction" in command_str:
                fail("sql restore failed")
            if interactive:
                (state / "pg_input.sql").write_bytes(sys.stdin.buffer.read())
            if "SELECT count(*) FROM virtual_keys" in command_str:
                print(read_state("pg_count", "3"))
            elif "SELECT COALESCE(sum(budget_used),0) FROM virtual_keys" in command_str:
                print(read_state("pg_sum", "4.0"))
            elif "SELECT count(*) || ' keys" in command_str:
                print(
                    f"{read_state('pg_count', '3')} keys, "
                    f"budget_used_sum={read_state('pg_sum', '4.0')}"
                )
            elif "information_schema.tables" in command_str:
                print(read_state("pg_tables", "audit_log"))
        raise SystemExit(0)
    if pod and pod.startswith("og-gateway"):
        if any("urllib.request" in part for part in command):
            if flag("FAIL_GATEWAY_HEALTH"):
                fail("health check failed")
            print("health ok")
        raise SystemExit(0)
    if pod == "og-kek-restore":
        raise SystemExit(0)
    raise SystemExit(0)

if cmd == "rollout":
    if len(rest) >= 2 and rest[1] == "status":
        deploy = rest[2] if len(rest) > 2 else ""
        if "og-gateway" in deploy and flag("FAIL_GATEWAY_ROLLOUT"):
            fail("gateway rollout failed")
        if "og-redis" in deploy and flag("FAIL_REDIS_ROLLOUT"):
            fail("redis rollout failed")
        raise SystemExit(0)
    if len(rest) >= 2 and rest[1] == "restart":
        restarts = int(read_state("redis_restarts", "0")) + 1
        write_state("redis_restarts", str(restarts))
        raise SystemExit(0)

if cmd == "logs":
    print("fake job logs")
    raise SystemExit(0)

raise SystemExit(0)
"""
    _write_executable(bin_dir / "kubectl", script)


def _install_psql_stub(bin_dir: Path) -> None:
    script = r"""#!/usr/bin/env bash
set -eu
python3 - "$STUB_LOG" "$@" <<'PY'
import json, sys
with open(sys.argv[1], "a") as handle:
    handle.write(json.dumps(["psql", *sys.argv[2:]]) + "\n")
PY
if [ "${PSQL_FAIL:-0}" = "1" ]; then
  printf 'simulated psql failure\n' >&2
  exit 1
fi
if [ -n "${PSQL_RESTORE_RESULT:-}" ]; then
  printf '%s\n' "$PSQL_RESTORE_RESULT"
fi
"""
    _write_executable(bin_dir / "psql", script)


def _install_pg_dump_stub(bin_dir: Path) -> None:
    script = r"""#!/usr/bin/env bash
set -eu
python3 - "$STUB_LOG" "$@" <<'PY'
import json, sys
with open(sys.argv[1], "a") as handle:
    handle.write(json.dumps(["pg_dump", *sys.argv[2:]]) + "\n")
PY
cat "${PG_DUMP_FIXTURE}"
"""
    _write_executable(bin_dir / "pg_dump", script)


def _install_redis_stub(bin_dir: Path) -> None:
    script = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["STUB_STATE"])
log_path = Path(os.environ["STUB_LOG"])
args = sys.argv[1:]
with log_path.open("a") as handle:
    handle.write(json.dumps(["redis-cli", *args]) + "\n")

imported = (state / "redis_imported").exists()
command = " ".join(
    token for token in args if token not in {"-u"} and not token.startswith("redis")
)
if "--rdb" in args:
    idx = args.index("--rdb")
    Path(args[idx + 1]).write_bytes(b"FAKE-RDB")
    raise SystemExit(0)
if "INFO keyspace" in command:
    if imported:
        print(
            (state / "redis_post_info").read_text()
            if (state / "redis_post_info").exists()
            else ""
        )
    else:
        print(
            (state / "redis_pre_info").read_text()
            if (state / "redis_pre_info").exists()
            else ""
        )
    raise SystemExit(0)
if "DBSIZE" in command:
    if imported:
        print(
            (state / "redis_post_dbsize").read_text()
            if (state / "redis_post_dbsize").exists()
            else "0"
        )
    else:
        print(
            (state / "redis_pre_dbsize").read_text()
            if (state / "redis_pre_dbsize").exists()
            else "0"
        )
    raise SystemExit(0)
if "PING" in command:
    if os.environ.get("REDIS_PING_FAIL") == "1":
        sys.stderr.write("ping failed\n")
        raise SystemExit(1)
    print("PONG")
    raise SystemExit(0)
raise SystemExit(0)
"""
    _write_executable(bin_dir / "redis-cli", script)


def no_flush(calls: list[list[str]]) -> bool:
    return not any("FLUSHALL" in " ".join(call) for call in calls)


def _make_backup(tmp_path: Path, *, sql: str | None = None) -> Path:
    backup = tmp_path / "backup"
    backup.mkdir()
    if sql is not None:
        (backup / "postgres.sql").write_text(sql)
    (backup / "redis-verify.json").write_text(json.dumps({"redis_keys_count": 2}))
    (backup / "redis.rdb").write_bytes(b"FAKE-RDB")
    return backup


def _run_script(
    script: str,
    env: dict[str, str],
    tmp_path: Path,
    *args: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPTS / script), *args],
        env=env,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )


def call_prefix(call: list[str], prefix: list[str]) -> bool:
    return len(call) >= len(prefix) and call[: len(prefix)] == prefix


# ── External Redis restore ─────────────────────────────────────────────────


def test_external_redis_unsupported_import_changes_nothing(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://target:6379/0",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "restore complete" not in result.stderr
    assert "cannot restore external Redis RDB safely" in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    assert not any(call and call[0] == "psql" for call in calls)
    assert not any(call and call[0] == "redis-cli" for call in calls)
    assert no_flush(calls)


def test_external_redis_skip_is_explicit_and_incomplete(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://target:6379/0",
            "REDIS_RESTORE_MODE": "skip",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode == 3
    assert "restore INCOMPLETE" in result.stderr
    assert "restore complete" not in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    psql_calls = [call for call in calls if call and call[0] == "psql"]
    assert len(psql_calls) == 1
    assert "--single-transaction" in psql_calls[0]
    assert "ON_ERROR_STOP=1" in psql_calls[0]
    assert not any(call and call[0] == "redis-cli" for call in calls)
    assert no_flush(calls)
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "incomplete"
    assert status["components"]["redis"] == "skipped-incomplete"

    env_verify = dict(env)
    env_verify.pop("MODE", None)
    env_verify.pop("DATABASE_URL", None)
    verify = _run_script("verify-restore.sh", env_verify, tmp_path, "--offline")
    assert verify.returncode != 0
    assert "restore status is 'incomplete'" in verify.stderr
    assert "full recovery verified" not in verify.stderr


def test_external_redis_fresh_import_is_verified(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    (Path(env["STUB_STATE"]) / "redis_pre_dbsize").write_text("0")
    (Path(env["STUB_STATE"]) / "redis_post_dbsize").write_text("2")
    importer = tmp_path / "import-redis.sh"
    _write_executable(
        importer,
        """#!/usr/bin/env bash
set -eu
python3 - "$STUB_LOG" "$REDIS_URL" "$BACKUP_REDIS_RDB" <<'PY'
import json, sys
with open(sys.argv[1], "a") as handle:
    handle.write(json.dumps(["import", sys.argv[2], sys.argv[3]]) + "\\n")
PY
[ -f "$BACKUP_REDIS_RDB" ] || exit 1
touch "$STUB_STATE/redis_imported"
[ "${IMPORT_FAIL:-0}" = "1" ] && exit 1
exit 0
""",
    )
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://target:6379/0",
            "REDIS_RESTORE_MODE": "import",
            "REDIS_RESTORE_IMPORT_CMD": str(importer),
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "restore complete" in result.stderr
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "complete"
    assert status["components"]["redis"] == "restored"
    calls = _read_log(Path(env["STUB_LOG"]))
    assert no_flush(calls)
    import_calls = [call for call in calls if call and call[0] == "import"]
    assert len(import_calls) == 1
    assert import_calls[0][2].endswith("redis.rdb")


def test_external_redis_import_refuses_non_fresh_target(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    state = Path(env["STUB_STATE"])
    (state / "redis_pre_info").write_text("db0:keys=5,expires=0,avg_ttl=0\n")
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://target:6379/0",
            "REDIS_RESTORE_MODE": "import",
            "REDIS_RESTORE_IMPORT_CMD": "true",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "not fresh" in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    assert not any(call and call[0] == "psql" for call in calls)
    assert not any(call and call[0] == "import" for call in calls)
    assert no_flush(calls)


def test_external_redis_import_verification_mismatch_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    state = Path(env["STUB_STATE"])
    (state / "redis_pre_dbsize").write_text("0")
    (state / "redis_post_dbsize").write_text("3")
    importer = tmp_path / "import-redis.sh"
    _write_executable(importer, '#!/usr/bin/env bash\ntouch "$STUB_STATE/redis_imported"\n')
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://target:6379/0",
            "REDIS_RESTORE_MODE": "import",
            "REDIS_RESTORE_IMPORT_CMD": str(importer),
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "expected 2 keys, got 3" in result.stderr
    assert "restore complete" not in result.stderr
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "incomplete"
    assert no_flush(_read_log(Path(env["STUB_LOG"])))


def test_k8s_external_redis_preflight_prevents_service_changes(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    env.update(
        {
            "MODE": "k8s",
            "NAMESPACE": "og",
            "RELEASE": "og",
            "BACKUP_DIR": str(backup),
            "REDIS_URL": "redis://target:6379/0",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "cannot restore external Redis RDB safely" in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    assert not any(call_prefix(call, ["scale"]) for call in calls)
    assert not any(call and call[0] == "psql" for call in calls)
    assert no_flush(calls)
    assert not any(call_prefix(call, ["apply"]) for call in calls)


def test_k8s_external_redis_skip_leaves_redis_untouched(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = _make_backup(tmp_path, sql="SELECT 1;\n")
    env.update(
        {
            "MODE": "k8s",
            "NAMESPACE": "og",
            "RELEASE": "og",
            "BACKUP_DIR": str(backup),
            "REDIS_URL": "redis://target:6379/0",
            "REDIS_RESTORE_MODE": "skip",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode == 3
    assert "restore INCOMPLETE" in result.stderr
    assert "restore complete" not in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    assert not any(call and call[0] == "redis-cli" for call in calls)
    assert no_flush(calls)
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "incomplete"
    assert status["components"]["redis"] == "skipped-incomplete"
    assert status["components"]["postgres"] == "restored"


# ── Bundled Redis offline Job restore ──────────────────────────────────────


def _bundled_backup(tmp_path: Path, *, expected_keys: int = 4) -> tuple[Path, bytes]:
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "postgres.sql").write_text("SELECT 1;\n")
    archive = b"RESTORED-REDIS-FIXTURE-DISTINCT-FROM-LIVE"
    (backup / "redis-data.tar").write_bytes(archive)
    (backup / "redis-verify.json").write_text(json.dumps({"redis_keys_count": expected_keys}))
    return backup, archive


def _bundled_env(tmp_path: Path, bin_dir: Path, backup: Path) -> dict[str, str]:
    env = _base_env(tmp_path, bin_dir)
    state = Path(env["STUB_STATE"])
    (state / "redis_dbsize").write_text("4")
    (state / "redis_replicas").write_text("1")
    (state / "gateway_replicas").write_text("1")
    env.update(
        {
            "MODE": "k8s",
            "NAMESPACE": "og",
            "RELEASE": "og",
            "BACKUP_DIR": str(backup),
            "RESTORE_TIMEOUT": "2",
        }
    )
    return env


def test_k8s_bundled_redis_restores_offline_clean_volume_and_reloads(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    backup, archive = _bundled_backup(tmp_path)
    env = _bundled_env(tmp_path, bin_dir, backup)
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode == 0, result.stderr
    state = Path(env["STUB_STATE"])
    assert (state / "job_created_redis_replicas").read_text().strip() == "0"
    manifest = (state / "last_apply.yaml").read_text()
    assert "kind: Job" in manifest
    assert "claimName: og-redis-data" in manifest
    assert "backoffLimit: 0" in manifest
    assert (state / "extracted_archive.tar").read_bytes() == archive
    assert (state / "extracted").read_text().strip() == "1"
    assert (state / "redis_restarts").read_text().strip() == "1"
    pg_input = (state / "pg_input.sql").read_text()
    assert pg_input == "SELECT 1;\n"
    calls = _read_log(Path(env["STUB_LOG"]))
    pg_execs = [
        call
        for call in calls
        if call_prefix(call, ["-n", "og", "exec"])
        and any("og-postgres" in item for item in call)
        and any("psql" in item for item in call)
    ]
    assert pg_execs, calls
    assert any("--single-transaction" in item for item in pg_execs[0])
    assert any("ON_ERROR_STOP=1" in item for item in pg_execs[0])
    dbsize_calls = [
        call
        for call in calls
        if call_prefix(call, ["-n", "og", "exec"]) and any(item == "DBSIZE" for item in call)
    ]
    assert len(dbsize_calls) == 2
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "complete"
    assert status["components"]["redis"] == "restored"
    assert status["components"]["postgres"] == "restored"


def test_k8s_bundled_redis_extraction_failure_fails_job(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    backup, _ = _bundled_backup(tmp_path)
    env = _bundled_env(tmp_path, bin_dir, backup)
    env["FAIL_EXTRACTION"] = "1"
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "extraction failed" in result.stderr
    assert "restore complete" not in result.stderr
    state = Path(env["STUB_STATE"])
    assert (state / "redis_replicas").read_text().strip() == "0"
    assert not (state / "extracted").exists()
    assert (state / "job_exists").read_text().strip() == "0"
    status = json.loads((backup / "restore-status.json").read_text())
    assert status["status"] == "incomplete"


def test_k8s_bundled_redis_volume_detach_failure_stops_restore(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    backup, _ = _bundled_backup(tmp_path)
    env = _bundled_env(tmp_path, bin_dir, backup)
    env["FAIL_JOB_READY"] = "1"
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "failed to start or mount PVC" in result.stderr
    assert "restore complete" not in result.stderr
    state = Path(env["STUB_STATE"])
    assert (state / "redis_replicas").read_text().strip() == "0"
    assert (state / "job_exists").read_text().strip() == "0"


def test_k8s_bundled_redis_restart_load_verification_failure(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    backup, _ = _bundled_backup(tmp_path)
    env = _bundled_env(tmp_path, bin_dir, backup)
    env["RESTART_LOADS_ZERO"] = "1"
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "expected 4 keys, got 0" in result.stderr
    assert "restore complete" not in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    assert any(call_prefix(call, ["-n", "og", "rollout", "restart"]) for call in calls)


# ── Verification readiness and expectations ────────────────────────────────


def _verify_setup(
    tmp_path: Path, *, verify_json: dict[str, object] | None = None
) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_kubectl_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = tmp_path / "backup"
    backup.mkdir()
    payload = (
        verify_json
        if verify_json is not None
        else {"virtual_keys_count": 3, "budget_used_sum": 4.0}
    )
    (backup / "verify.json").write_text(json.dumps(payload))
    env.update(
        {
            "NAMESPACE": "og",
            "RELEASE": "og",
            "BACKUP_DIR": str(backup),
            "VERIFY_READY_TIMEOUT": "2s",
        }
    )
    return env, backup


def test_verify_zero_replicas_is_not_full_recovery(tmp_path: Path) -> None:
    env, backup = _verify_setup(tmp_path)
    (Path(env["STUB_STATE"]) / "gateway_replicas").write_text("0")
    full = _run_script("verify-restore.sh", env, tmp_path, str(backup))
    assert full.returncode != 0
    assert "scaled to 0" in full.stderr
    assert "NOT verified" in full.stderr
    assert "full recovery verified" not in full.stderr
    assert "backup expectations match" in full.stdout
    offline = _run_script("verify-restore.sh", env, tmp_path, "--offline", str(backup))
    assert offline.returncode == 0, offline.stderr
    assert "offline data verification passed" in offline.stderr
    assert "NOT verified" in offline.stderr
    assert "full recovery verified" not in offline.stderr


def test_verify_failed_pod_lookup_is_discovery_error(tmp_path: Path) -> None:
    env, backup = _verify_setup(tmp_path)
    env["FAIL_GATEWAY_POD_DISCOVERY"] = "1"
    result = _run_script("verify-restore.sh", env, tmp_path, str(backup))
    assert result.returncode != 0
    assert "failed to discover gateway pod" in result.stderr
    assert "skipping" not in result.stderr
    assert "full recovery verified" not in result.stderr


@pytest.mark.parametrize("flag_name", ["FAIL_GATEWAY_ROLLOUT", "FAIL_GATEWAY_HEALTH"])
def test_verify_failed_startup_is_not_full_recovery(tmp_path: Path, flag_name: str) -> None:
    env, backup = _verify_setup(tmp_path)
    env[flag_name] = "1"
    result = _run_script("verify-restore.sh", env, tmp_path, str(backup))
    assert result.returncode != 0
    assert "full recovery verified" not in result.stderr


def test_verify_healthy_rollout_reports_full_recovery(tmp_path: Path) -> None:
    env, backup = _verify_setup(tmp_path)
    result = _run_script("verify-restore.sh", env, tmp_path, str(backup))
    assert result.returncode == 0, result.stderr
    assert "backup expectations match" in result.stdout
    assert "full recovery verified" in result.stderr


@pytest.mark.parametrize(
    "verify_json",
    [
        {},
        {"virtual_keys_count": 3},
        {"budget_used_sum": 4.0},
        {"unverified": True, "reason": "virtual_keys rows not found in dump"},
    ],
)
def test_verify_missing_expectations_is_unverified(
    tmp_path: Path, verify_json: dict[str, object]
) -> None:
    env, backup = _verify_setup(tmp_path, verify_json=verify_json)
    result = _run_script("verify-restore.sh", env, tmp_path, "--offline", str(backup))
    assert result.returncode != 0
    assert "unverified" in result.stderr
    assert "backup expectations match" not in result.stdout
    assert "full recovery verified" not in result.stderr


# ── Backup expectations come from the dump snapshot ────────────────────────


def test_backup_expectations_match_dump_snapshot(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_pg_dump_stub(bin_dir)
    _install_psql_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    dump = tmp_path / "fixture.sql"
    dump.write_text(
        "CREATE TABLE public.virtual_keys (id integer, budget_used numeric);\n"
        "COPY public.virtual_keys (id, budget_used) FROM stdin;\n"
        "1\t1.5\n"
        "2\t2.5\n"
        "\\.\n"
    )
    backup = tmp_path / "backup"
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "PG_DUMP_FIXTURE": str(dump),
            "PSQL_RESTORE_RESULT": "99",
        }
    )
    result = _run_script("backup.sh", env, tmp_path)
    assert result.returncode == 0, result.stderr
    verify = json.loads((backup / "verify.json").read_text())
    assert verify["virtual_keys_count"] == 2
    assert verify["budget_used_sum"] == pytest.approx(4.0)
    assert not any(call and call[0] == "psql" for call in _read_log(Path(env["STUB_LOG"])))


def test_backup_missing_virtual_keys_marks_expectations_unverified(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_pg_dump_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    dump = tmp_path / "fixture.sql"
    dump.write_text("CREATE TABLE public.other (id integer);\n")
    backup = tmp_path / "backup"
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "PG_DUMP_FIXTURE": str(dump),
        }
    )
    result = _run_script("backup.sh", env, tmp_path)
    assert result.returncode == 0, result.stderr
    verify = json.loads((backup / "verify.json").read_text())
    assert verify.get("unverified") is True
    assert "virtual_keys_count" not in verify


def test_backup_direct_records_redis_expectations(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_pg_dump_stub(bin_dir)
    _install_redis_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    dump = tmp_path / "fixture.sql"
    dump.write_text("COPY public.virtual_keys (id, budget_used) FROM stdin;\n1\t0\n\\.\n")
    backup = tmp_path / "backup"
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "REDIS_URL": "redis://source:6379/0",
            "PG_DUMP_FIXTURE": str(dump),
        }
    )
    state = Path(env["STUB_STATE"])
    (state / "redis_pre_dbsize").write_text("7")
    result = _run_script("backup.sh", env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert (backup / "redis.rdb").read_bytes() == b"FAKE-RDB"
    redis_verify = json.loads((backup / "redis-verify.json").read_text())
    assert redis_verify["redis_keys_count"] == 7


# ── SQL transaction requirement (optional real Postgres integration) ───────


def test_direct_sql_restore_uses_single_transaction_on_late_failure(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install_psql_stub(bin_dir)
    env = _base_env(tmp_path, bin_dir)
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "postgres.sql").write_text(
        "DROP TABLE IF EXISTS virtual_keys;\n"
        "CREATE TABLE virtual_keys (id int);\n"
        "INSERT INTO virtual_keys VALUES (1);\n"
        "SELECT 1/0;\n"
    )
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": "postgresql://local/db",
            "PSQL_FAIL": "1",
        }
    )
    result = _run_script("restore.sh", env, tmp_path)
    assert result.returncode != 0
    assert "restore complete" not in result.stderr
    calls = _read_log(Path(env["STUB_LOG"]))
    psql_calls = [call for call in calls if call and call[0] == "psql"]
    assert psql_calls
    assert "--single-transaction" in psql_calls[0]
    assert "-v" in psql_calls[0]
    assert "ON_ERROR_STOP=1" in psql_calls[0]


@pytest.mark.skipif(
    not shutil.which("psql") or not os.environ.get("OG_TEST_POSTGRES_URL"),
    reason="requires psql and disposable OG_TEST_POSTGRES_URL",
)
def test_real_postgres_late_sql_failure_preserves_original_rows(
    tmp_path: Path,
) -> None:
    database_url = os.environ["OG_TEST_POSTGRES_URL"]
    subprocess.run(
        [
            "psql",
            database_url,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "DROP TABLE IF EXISTS virtual_keys; CREATE TABLE virtual_keys "
            "(id int primary key, budget_used numeric); "
            "INSERT INTO virtual_keys VALUES (1, 1.0);",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "postgres.sql").write_text(
        "DROP TABLE IF EXISTS virtual_keys;\n"
        "CREATE TABLE virtual_keys (id int primary key, budget_used numeric);\n"
        "INSERT INTO virtual_keys VALUES (2, 2.0);\n"
        "SELECT 1/0;\n"
    )
    env = os.environ.copy()
    env.update(
        {
            "MODE": "direct",
            "BACKUP_DIR": str(backup),
            "DATABASE_URL": database_url,
        }
    )
    result = subprocess.run(
        ["bash", str(SCRIPTS / "restore.sh")],
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    rows = subprocess.check_output(
        [
            "psql",
            database_url,
            "-Atqc",
            "SELECT id, budget_used FROM virtual_keys ORDER BY id;",
        ],
        text=True,
    ).strip()
    assert rows == "1|1.0"
