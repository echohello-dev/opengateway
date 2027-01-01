"""Limited Gemini Files API store (issue #130).

Supports the upload/list/get/delete flow the Google SDK uses while
keeping objects scoped to the authenticating key. Limits are configured
by ``GEMINI_FILES_MAX_FILE_BYTES``, ``GEMINI_FILES_MAX_BYTES`` and
``GEMINI_FILES_MAX_COUNT``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from typing import Any, cast

from opengateway.config import get_settings
from opengateway.errors import GatewayError, InvalidRequestError, error_spec


@dataclass
class StoredGeminiFile:
    id: str
    key_id: str
    display_name: str
    mime_type: str
    size_bytes: int
    data: bytes
    created_at: float
    sha256: str

    def resource(self) -> dict[str, Any]:
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.created_at))
        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.created_at + 48 * 3600))
        return {
            "name": f"files/{self.id}",
            "displayName": self.display_name,
            "mimeType": self.mime_type,
            "sizeBytes": str(self.size_bytes),
            "createTime": created,
            "updateTime": created,
            "expirationTime": expires,
            "sha256Hash": base64.b64encode(bytes.fromhex(self.sha256)).decode("ascii"),
            "uri": f"/v1/files/{self.id}",
            "state": "ACTIVE",
        }


_lock = threading.Lock()
_files: dict[str, StoredGeminiFile] = {}


def reset_gemini_file_store() -> None:
    with _lock:
        _files.clear()


def _normalize_id(name: str) -> str:
    value = name.strip()
    if value.startswith("files/"):
        value = value[len("files/") :]
    return value


def _key_files_locked(key_id: str) -> list[StoredGeminiFile]:
    return [item for item in _files.values() if item.key_id == key_id]


def store_file(
    key_id: str,
    *,
    data: bytes,
    mime_type: str,
    display_name: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    max_file = settings.gemini_files_max_file_bytes
    max_total = settings.gemini_files_max_bytes
    max_count = settings.gemini_files_max_count
    if max_file >= 0 and len(data) > max_file:
        raise GatewayError(
            f"file exceeds GEMINI_FILES_MAX_FILE_BYTES ({max_file} bytes)",
            code="invalid_request",
            param="file",
        )
    with _lock:
        existing = _key_files_locked(key_id)
        if max_count >= 0 and len(existing) >= max_count:
            raise GatewayError(
                f"file count limit reached (GEMINI_FILES_MAX_COUNT={max_count})",
                code="invalid_request",
                param="file",
            )
        used = sum(item.size_bytes for item in existing)
        if max_total >= 0 and used + len(data) > max_total:
            raise GatewayError(
                f"file storage limit reached (GEMINI_FILES_MAX_BYTES={max_total})",
                code="invalid_request",
                param="file",
            )
        file_id = f"file-{uuid.uuid4().hex}"
        stored = StoredGeminiFile(
            id=file_id,
            key_id=key_id,
            display_name=display_name or file_id,
            mime_type=mime_type or "application/octet-stream",
            size_bytes=len(data),
            data=data,
            created_at=time.time(),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        _files[file_id] = stored
        return stored.resource()


def list_files(key_id: str) -> dict[str, Any]:
    with _lock:
        items = sorted(_key_files_locked(key_id), key=lambda item: item.created_at)
        return {"files": [item.resource() for item in items]}


def get_file(key_id: str, name: str) -> dict[str, Any]:
    file_id = _normalize_id(name)
    with _lock:
        item = _files.get(file_id)
        if item is None or item.key_id != key_id:
            raise GatewayError(f"file not found: {name}", code="not_found")
        return item.resource()


def delete_file(key_id: str, name: str) -> dict[str, Any]:
    file_id = _normalize_id(name)
    with _lock:
        item = _files.get(file_id)
        if item is None or item.key_id != key_id:
            raise GatewayError(f"file not found: {name}", code="not_found")
        del _files[file_id]
    return {}


def parse_upload(
    content_type: str,
    body: bytes,
    *,
    filename: str | None = None,
) -> tuple[dict[str, Any], bytes, str | None, str]:
    """Return ``(metadata, data, filename, mime_type)`` from an upload body."""
    ctype = (content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if ctype in {"multipart/related", "multipart/form-data", "multipart/mixed"}:
        raw_message = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
        try:
            message = BytesParser(policy=policy.default).parsebytes(raw_message)
        except Exception as exc:
            raise InvalidRequestError("malformed multipart upload body", param="file") from exc
        metadata: dict[str, Any] = {}
        data = b""
        part_filename: str | None = None
        part_mime = "application/octet-stream"
        for part in message.walk():
            if part.is_multipart():
                continue
            payload_raw = part.get_payload(decode=True) or b""
            payload: bytes = (
                bytes(payload_raw) if isinstance(payload_raw, (bytes, bytearray)) else b""
            )
            part_type = part.get_content_type()
            if part_type == "application/json":
                try:
                    parsed = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise InvalidRequestError("invalid upload metadata JSON", param="file") from exc
                if isinstance(parsed, dict):
                    nested_file = parsed.get("file")
                    metadata = (
                        cast(dict[str, Any], nested_file)
                        if isinstance(nested_file, dict)
                        else parsed
                    )
            else:
                data = payload
                part_mime = part_type
                part_filename = part.get_filename()
        return metadata, data, part_filename or filename, part_mime
    if ctype == "application/json":
        try:
            parsed = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidRequestError("invalid upload JSON", param="file") from exc
        if not isinstance(parsed, dict):
            raise InvalidRequestError("upload JSON must be an object", param="file")
        raw_file = parsed.get("file")
        metadata = cast(dict[str, Any], raw_file) if isinstance(raw_file, dict) else parsed
        raw_data = metadata.pop("data", "") if isinstance(metadata, dict) else ""
        data = b""
        if isinstance(raw_data, str) and raw_data:
            try:
                data = base64.b64decode(raw_data)
            except Exception as exc:
                raise InvalidRequestError("invalid base64 file data", param="file") from exc
        return metadata, data, filename, str(metadata.get("mimeType") or "application/octet-stream")
    return {}, body, filename, content_type or "application/octet-stream"


def error_status_name(error: GatewayError) -> str:
    return error_spec(error.code).gemini_status
