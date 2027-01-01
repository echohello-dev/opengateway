"""Owner-only permissions for local SQLite state containing prompts/audit/secrets."""

from __future__ import annotations

import contextlib
import os


def prepare_private_sqlite_path(path: str) -> None:
    """Create missing parent directories 0700 and the database file 0600.

    No-op for ``:memory:`` databases. Existing parent directories are left
    untouched; newly created ones and readable SQLite database files are
    restricted to the owning user.
    """
    if path == ":memory:":
        return
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        existed = os.path.isdir(parent)
        os.makedirs(parent, exist_ok=True, mode=0o700)
        if not existed:
            with contextlib.suppress(OSError):
                os.chmod(parent, 0o700)
    if os.path.islink(abs_path):
        return
    if not os.path.exists(abs_path):
        fd = os.open(abs_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(abs_path, 0o600)
