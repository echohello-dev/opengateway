"""Owner-only local storage permissions and lightweight secret-at-rest sealing.

SQLite stores contain control-plane state (including short-lived device login
material), trace/audit data, response history and alert channel configuration.
This module centralises two safeguards used by those stores:

* directories are created/tightened to ``0700`` and SQLite database files
  (including WAL/SHM sidecars) to ``0600``;
* sensitive string values in persisted JSON documents (for example alert
  channel webhook URLs and Slack tokens, or an approved device-code token
  awaiting its single poll) are sealed with an HMAC-SHA256-CTR stream cipher
  keyed from ``ROOT_KEY`` before being written to disk.

The sealing helper is deliberately an integrity + confidentiality envelope for
local files and backups; it does not replace full-disk encryption or the
credential KEK used for provider credentials. Rotating ``ROOT_KEY``
invalidates pending device-login handoff tokens and stored channel secrets,
which should be re-saved after rotation.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
from typing import Any

from opengateway.credentials.crypto import _open, _seal  # type: ignore[attr-defined]

_SEAL_MARKER = "__og_sealed__"
_SECRET_MARKERS = (
    "secret",
    "token",
    "password",
    "passwd",
    "webhook",
    "credential",
    "authorization",
    "api_key",
    "apikey",
    "private_key",
    "private-key",
)


def is_secret_key(key: str) -> bool:
    """Return True when a config field name implies credential material."""
    normalized = str(key).strip().lower().replace("-", "_")
    if normalized in {"to", "recipients", "from", "channel", "address", "name", "kind"}:
        return False
    compact = normalized.replace("_", "")
    if compact.endswith("tokens"):
        # Usage counters such as ``total_tokens`` are not credentials.
        return False
    return any(marker.replace("_", "") in compact for marker in _SECRET_MARKERS)


def secure_dir(path: str | Path) -> Path:
    """Create (if needed) and tighten a directory to owner-only ``0700``."""
    target = Path(path)
    if str(target) in {"", ".", ":"}:
        return target
    with contextlib.suppress(OSError):
        target.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target, 0o700)
    return target


def secure_file(path: str | Path, mode: int = 0o600) -> None:
    """Tighten an existing file to owner-only permissions (best effort)."""
    if str(path) == ":memory:":
        return
    with contextlib.suppress(OSError):
        if Path(path).exists():
            os.chmod(path, mode)


def secure_sqlite_path(path: str | Path) -> Path:
    """Prepare a SQLite path so the DB and sidecars are owner-only.

    Creates a missing database file with mode ``0600`` before SQLite opens it
    (so the initial file and WAL/SHM sidecars are not created with the
    process umask), and tightens any existing database and sidecars.
    """
    target = Path(path)
    if str(target) == ":memory:":
        return target
    secure_dir(target.parent)
    if not target.exists():
        with contextlib.suppress(OSError):
            fd = os.open(target, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
    secure_file(target)
    for suffix in ("-wal", "-shm", "-journal"):
        secure_file(str(target) + suffix)
    return target


def secure_sqlite_connection(path: str | Path) -> None:
    """Re-tighten a SQLite database and any WAL/SHM sidecars."""
    secure_sqlite_path(path)


def _key_material(root_key: str) -> bytes:
    return hashlib.sha256(b"opengateway-local-secret-v1\x00" + root_key.encode("utf-8")).digest()


def seal_text(plaintext: str, root_key: str) -> dict[str, Any]:
    """Return a self-describing sealed envelope for ``plaintext``."""
    sealed = _seal(_key_material(root_key), plaintext.encode("utf-8"))
    sealed[_SEAL_MARKER] = True
    return sealed


def is_sealed(value: Any) -> bool:
    return isinstance(value, dict) and value.get(_SEAL_MARKER) is True


def open_text(value: Any, root_key: str) -> str:
    """Decrypt a sealed value or return an unsealed legacy string unchanged."""
    if is_sealed(value):
        return _open(_key_material(root_key), value).decode("utf-8")
    if value is None:
        return ""
    return str(value)


def seal_config(config: Any, root_key: str) -> Any:
    """Recursively seal string values stored under credential-like keys."""
    if isinstance(config, dict):
        result: dict[str, Any] = {}
        for key, value in config.items():
            key_text = str(key)
            if is_secret_key(key_text) and isinstance(value, str) and value:
                result[key_text] = seal_text(value, root_key)
            else:
                result[key_text] = seal_config(value, root_key)
        return result
    if isinstance(config, list):
        return [seal_config(item, root_key) for item in config]
    if isinstance(config, tuple):
        return [seal_config(item, root_key) for item in config]
    return config


def open_config(config: Any, root_key: str) -> Any:
    """Reverse :func:`seal_config`; unsealed legacy values pass through."""
    if is_sealed(config):
        try:
            return open_text(config, root_key)
        except Exception:
            return config
    if isinstance(config, dict):
        return {str(key): open_config(value, root_key) for key, value in config.items()}
    if isinstance(config, list):
        return [open_config(item, root_key) for item in config]
    return config
