"""User-only CLI profile storage (ADR-011 / issue #144).

Profiles live in ``$OG_CONFIG_DIR`` (default ``~/.config/opengateway``) in
``credentials.json`` with directory mode 0700 and file mode 0600. Tokens are
never printed by status/logout commands.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opengateway.cli.masking import mask_secret


def config_dir() -> Path:
    override = os.environ.get("OG_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "opengateway"
    return Path.home() / ".config" / "opengateway"


def credentials_path() -> Path:
    return config_dir() / "credentials.json"


@dataclass
class Profile:
    name: str
    base_url: str | None = None
    token: str | None = None
    preset: str | None = None
    user: dict[str, Any] | None = None
    admin_key_id: str | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "baseUrl": self.base_url,
            "preset": self.preset,
            "adminKeyId": self.admin_key_id,
            "user": self.user,
            "hasToken": bool(self.token),
            "token": mask_secret(self.token) if self.token else None,
        }


def _tighten_permissions(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    with contextlib.suppress(OSError):
        if path.exists():
            os.chmod(path, 0o600)


def _load_raw() -> dict[str, Any]:
    path = credentials_path()
    if not path.exists():
        return {"version": 1, "profiles": {}}
    _tighten_permissions(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "profiles": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
        return {"version": 1, "profiles": {}}
    return raw


def get_profile(name: str) -> Profile:
    raw = _load_raw()
    data = raw.get("profiles", {}).get(name)
    if not isinstance(data, dict):
        return Profile(name=name)
    return Profile(
        name=name,
        base_url=data.get("base_url") if isinstance(data.get("base_url"), str) else None,
        token=data.get("token") if isinstance(data.get("token"), str) else None,
        preset=data.get("preset") if isinstance(data.get("preset"), str) else None,
        user=data.get("user") if isinstance(data.get("user"), dict) else None,
        admin_key_id=(
            data.get("admin_key_id") if isinstance(data.get("admin_key_id"), str) else None
        ),
    )


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def save_profile(profile: Profile) -> Path:
    path = credentials_path()
    _ensure_dir(path.parent)
    raw = _load_raw()
    profiles = raw.setdefault("profiles", {})
    profiles[profile.name] = {
        "base_url": profile.base_url,
        "token": profile.token,
        "preset": profile.preset,
        "user": profile.user,
        "admin_key_id": profile.admin_key_id,
    }
    raw["version"] = 1
    payload = json.dumps(raw, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".credentials-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    return path


def delete_profile(name: str) -> bool:
    path = credentials_path()
    if not path.exists():
        return False
    raw = _load_raw()
    profiles = raw.get("profiles", {})
    if name not in profiles:
        return False
    del profiles[name]
    raw["profiles"] = profiles
    if profiles:
        fd, tmp_name = tempfile.mkstemp(prefix=".credentials-", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(raw, indent=2, sort_keys=True) + "\n")
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()
    return True


def list_profiles() -> list[str]:
    raw = _load_raw()
    return sorted(str(name) for name in raw.get("profiles", {}))
