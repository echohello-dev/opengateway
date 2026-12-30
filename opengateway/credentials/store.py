"""File-backed encrypted store for provider credential records.

The on-disk file contains only metadata and encrypted envelopes. It is
written atomically with owner-only permissions and is safe to include in
a database/file backup as long as the KEK is backed up separately.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:  # POSIX advisory locks; Windows falls back to the process lock.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]


class CredentialStoreError(Exception):
    """The encrypted credential store file is unreadable or corrupt."""


_process_locks_guard = threading.Lock()
_process_locks: dict[str, threading.Lock] = {}


def _process_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _process_locks_guard:
        return _process_locks.setdefault(key, threading.Lock())


@contextlib.contextmanager
def _locked_store_file(path: Path, *, exclusive: bool = True) -> Iterator[None]:
    """Serialise store access across threads and processes via an advisory lock."""
    lock = _process_lock_for(path)
    with lock:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = path.with_name(f".{path.name}.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a+", encoding="utf-8") as handle:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                if fcntl is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True, slots=True)
class StoredCredentialRecord:
    name: str
    provider: str
    kind: str
    envelope: dict[str, Any]
    created_at: str
    updated_at: str
    companion_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "kind": self.kind,
            "envelope": self.envelope,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "companion_keys": list(self.companion_keys),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoredCredentialRecord:
        if not isinstance(data, dict) or not isinstance(data.get("envelope"), dict):
            raise CredentialStoreError("malformed credential record")
        name = data.get("name")
        provider = data.get("provider")
        kind = data.get("kind")
        if not isinstance(name, str) or not name:
            raise CredentialStoreError("malformed credential record metadata")
        if not isinstance(provider, str) or not provider:
            raise CredentialStoreError("malformed credential record metadata")
        if not isinstance(kind, str) or not kind:
            raise CredentialStoreError("malformed credential record metadata")
        companion_keys = data.get("companion_keys") or []
        if not isinstance(companion_keys, list):
            raise CredentialStoreError("malformed companion keys in credential record")
        return cls(
            name=name,
            provider=provider,
            kind=kind,
            envelope=dict(data["envelope"]),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            companion_keys=tuple(str(key) for key in companion_keys),
        )


class EncryptedFileCredentialStore:
    """JSON file store keyed by credential name."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read_all(self) -> dict[str, StoredCredentialRecord]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CredentialStoreError(f"credential store is not readable: {self.path}") from exc
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CredentialStoreError(f"credential store is not valid JSON: {self.path}") from exc
        if not isinstance(payload, dict):
            raise CredentialStoreError("credential store must be a JSON object")
        records = payload.get("credentials", {})
        if not isinstance(records, dict):
            raise CredentialStoreError("credential store credentials must be an object")
        result: dict[str, StoredCredentialRecord] = {}
        for name, record in records.items():
            parsed = StoredCredentialRecord.from_dict(record)
            if parsed.name != str(name):
                raise CredentialStoreError("credential store record name does not match its key")
            result[str(name)] = parsed
        return result

    def _write_all(self, records: dict[str, StoredCredentialRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "version": 1,
            "credentials": {name: records[name].to_dict() for name in sorted(records)},
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            dir=str(self.path.parent),
        )
        try:
            os.chmod(temp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise

    def list_records(self) -> list[StoredCredentialRecord]:
        with self._lock, _locked_store_file(self.path, exclusive=False):
            return sorted(self._read_all().values(), key=lambda record: record.name)

    def get_record(self, name: str) -> StoredCredentialRecord | None:
        with self._lock, _locked_store_file(self.path, exclusive=False):
            return self._read_all().get(name)

    def put_record(self, record: StoredCredentialRecord) -> None:
        with self._lock, _locked_store_file(self.path, exclusive=True):
            records = self._read_all()
            records[record.name] = record
            self._write_all(records)

    def delete_record(self, name: str) -> bool:
        with self._lock, _locked_store_file(self.path, exclusive=True):
            records = self._read_all()
            if name not in records:
                return False
            del records[name]
            self._write_all(records)
            return True

    def transform_records(
        self,
        transform: Callable[[StoredCredentialRecord], StoredCredentialRecord],
    ) -> int:
        """Apply ``transform(record) -> record`` atomically under one lock.

        Returns the number of records changed. Any exception aborts the whole
        rewrite without touching the on-disk file.
        """
        with self._lock, _locked_store_file(self.path, exclusive=True):
            records = self._read_all()
            changed = 0
            rewritten: dict[str, StoredCredentialRecord] = {}
            for name in sorted(records):
                current = records[name]
                updated = transform(current)
                if updated != current:
                    changed += 1
                rewritten[updated.name] = updated
            if changed:
                self._write_all(rewritten)
            return changed
