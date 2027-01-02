"""Throwaway gateway and mock upstream for the dashboard Playwright tests.

State lives in a temporary directory that is removed on exit. The process
environment is rebuilt from scratch, and the working directory is that
temporary directory, so no developer ``.env`` or provider key can leak in.
"""

from __future__ import annotations

import os
import shutil
import signal
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GATEWAY_PORT = 4175
UPSTREAM_PORT = 9175
# Throwaway value, mirrored in tests/dashboard/dashboard.spec.mjs.
ROOT_KEY = "sk-root-dashboard-e2e-throwaway"


def main() -> None:
    state = Path(tempfile.mkdtemp(prefix="og-dashboard-e2e-"))
    keep = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    os.environ.clear()
    os.environ.update(keep)
    os.environ.update(
        {
            "ROOT_KEY": ROOT_KEY,
            "VERIFIER_ROOT": "dashboard-e2e-verifier-root-0123456789abcdef",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{UPSTREAM_PORT}/v1",
            "OUTBOUND_ALLOW_PRIVATE_NETWORKS": "1",
            # No model ships with a price; without one, cost and spend stay unknown.
            "ROUTES_JSON": '[{"model":"gpt-4o-mini","primary":"openai",'
            '"input_price_per_1k":0.5,"output_price_per_1k":1.5}]',
            "CONTROL_PLANE_DB_PATH": str(state / "control-plane.db"),
            "TRACE_DB_PATH": str(state / "traces.db"),
            "BUDGET_DB_PATH": str(state / "budgets.db"),
            "BUDGET_SPOOL_PATH": str(state / "budget-spool"),
            "AUDIT_DB_PATH": str(state / "audit.db"),
            "CREDENTIAL_STORE_PATH": str(state / "credentials.json"),
            "CREDENTIAL_KEK_FILE": str(state / "kek"),
        }
    )
    os.chdir(state)
    sys.path[:0] = [str(REPO), str(REPO / "tests")]

    import uvicorn
    from mock_upstream import Handler

    from opengateway.credentials.crypto import generate_kek_file

    generate_kek_file(str(state / "kek"))
    upstream = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), Handler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    # uvicorn re-raises the stop signal after shutdown; exit cleanly so the
    # temporary directory is still removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        uvicorn.run(
            "opengateway.main:app", host="127.0.0.1", port=GATEWAY_PORT, log_level="warning"
        )
    finally:
        shutil.rmtree(state, ignore_errors=True)


if __name__ == "__main__":
    main()
