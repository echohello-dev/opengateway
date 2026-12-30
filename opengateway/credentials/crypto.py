"""Envelope encryption for stored provider credentials.

Credentials are encrypted at rest with a random 256-bit data key per
record. The data key is wrapped by the configured key-encryption key
(KEK): either a file on a shared volume hold-out path (``CREDENTIAL_KEK_FILE``)
or an AWS KMS key (``CREDENTIAL_KMS_KEY_ID``).

The authenticated stream cipher here is built from stdlib primitives only:
HMAC-SHA256 in counter mode supplies the keystream, and a separate
HMAC-SHA256 key authenticates the nonce and ciphertext (encrypt-then-MAC).
It is versioned (``v: 1``) so a future implementation can migrate records
without guessing at the envelope format.

Security properties:
- unique 128-bit random nonce per seal, so a data key is never reused with
  the same keystream;
- separate encryption and MAC keys derived from the key material;
- constant-time tag comparison;
- a wrong KEK fails before the credential payload is decrypted;
- the credential name and KEK id are bound as authenticated data (MAC AAD
  for file/derived KEKs, KMS ``EncryptionContext`` + explicit ``KeyId`` for
  KMS), so envelopes cannot be swapped between records.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any, Protocol


class CredentialCryptoError(Exception):
    """Base class for credential encryption/configuration failures."""


class CredentialConfigurationError(CredentialCryptoError):
    """The credential store is missing or has conflicting key configuration."""


class CredentialDecryptionError(CredentialCryptoError):
    """A stored credential could not be decrypted with the current KEK."""


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(data: str) -> bytes:
    try:
        return base64.b64decode(data.encode("ascii"), validate=True)
    except Exception as exc:  # pragma: no cover - malformed envelopes
        raise CredentialDecryptionError("malformed encrypted credential") from exc


def _derive_keys(key_material: bytes) -> tuple[bytes, bytes]:
    master = hashlib.sha256(b"opengateway-credential-kek-v1\x00" + key_material).digest()
    enc_key = hmac.new(master, b"encryption", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"authentication", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    produced = 0
    counter = 0
    while produced < length:
        block = hmac.new(
            enc_key,
            nonce + counter.to_bytes(8, "big"),
            hashlib.sha256,
        ).digest()
        chunks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(chunks)[:length]


def _context_bytes(context: dict[str, str] | None) -> bytes:
    if not context:
        return b""
    return json.dumps(context, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _tag_payload(aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return b"ogenc1\x00" + len(aad).to_bytes(4, "big") + aad + nonce + ciphertext


def _seal(
    key_material: bytes,
    plaintext: bytes,
    *,
    context: dict[str, str] | None = None,
) -> dict[str, Any]:
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(key_material)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream, strict=True))
    aad = _context_bytes(context)
    tag = hmac.new(
        mac_key,
        _tag_payload(aad, nonce, ciphertext),
        hashlib.sha256,
    ).digest()
    return {
        "v": 1,
        "alg": "hmac-sha256-ctr+hmac-sha256",
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
        "tag": _b64e(tag),
    }


def _open(
    key_material: bytes,
    sealed: dict[str, Any],
    *,
    context: dict[str, str] | None = None,
) -> bytes:
    if sealed.get("v") != 1:
        raise CredentialDecryptionError("unsupported encrypted credential version")
    nonce = _b64d(str(sealed.get("nonce", "")))
    if len(nonce) != 16:
        raise CredentialDecryptionError("malformed encrypted credential nonce")
    ciphertext = _b64d(str(sealed.get("ciphertext", "")))
    tag = _b64d(str(sealed.get("tag", "")))
    enc_key, mac_key = _derive_keys(key_material)
    aad = _context_bytes(context)
    expected = hmac.new(
        mac_key,
        _tag_payload(aad, nonce, ciphertext),
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(expected, tag):
        raise CredentialDecryptionError("credential decryption failed: key mismatch or tamper")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))


def credential_context(credential_name: str, key_id: str) -> dict[str, str]:
    """Authenticated context binding an envelope to a credential and KEK."""
    return {
        "opengateway:credential_name": credential_name,
        "opengateway:key_id": key_id,
    }


class KeyWrapper(Protocol):
    """Wraps and unwraps per-record data keys (KEK abstraction)."""

    key_id: str

    def wrap(
        self,
        data_key: bytes,
        *,
        context: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def unwrap(
        self,
        wrapped: dict[str, Any],
        *,
        context: dict[str, str] | None = None,
    ) -> bytes: ...


class FileKekWrapper:
    """KEK backed by a file shared by replicas (for example an RWX volume)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise CredentialConfigurationError(
                f"credential KEK file is not readable: {self.path}"
            ) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CredentialConfigurationError(
                    f"credential KEK path is not a regular file: {self.path}"
                )
            if info.st_mode & 0o077:
                raise CredentialConfigurationError(
                    f"credential KEK file must be owner-only (chmod 600): {self.path}"
                )
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                chunks.append(chunk)
            material = b"".join(chunks)
        finally:
            os.close(fd)
        if not material.strip():
            raise CredentialConfigurationError(f"credential KEK file is empty: {self.path}")
        self._material = material
        self.key_id = "file:" + hashlib.sha256(material).hexdigest()[:32]

    def wrap(
        self,
        data_key: bytes,
        *,
        context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {"wrap": "file-kek", "sealed": _seal(self._material, data_key, context=context)}

    def unwrap(
        self,
        wrapped: dict[str, Any],
        *,
        context: dict[str, str] | None = None,
    ) -> bytes:
        if wrapped.get("wrap") != "file-kek" or not isinstance(wrapped.get("sealed"), dict):
            raise CredentialDecryptionError("unsupported KEK wrap format")
        return _open(self._material, wrapped["sealed"], context=context)


class DerivedKekWrapper:
    """In-process KEK derived from a secret (used for small encrypted stores)."""

    def __init__(self, secret: str | bytes, *, label: str) -> None:
        material = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        self._material = hashlib.sha256(
            b"opengateway-derived-kek-v1\x00" + label.encode("utf-8") + b"\x00" + material
        ).digest()
        self.key_id = "derived:" + label + ":" + hashlib.sha256(self._material).hexdigest()[:32]

    def wrap(
        self,
        data_key: bytes,
        *,
        context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {"wrap": "derived-kek", "sealed": _seal(self._material, data_key, context=context)}

    def unwrap(
        self,
        wrapped: dict[str, Any],
        *,
        context: dict[str, str] | None = None,
    ) -> bytes:
        if wrapped.get("wrap") != "derived-kek" or not isinstance(wrapped.get("sealed"), dict):
            raise CredentialDecryptionError("unsupported KEK wrap format")
        return _open(self._material, wrapped["sealed"], context=context)


class AwsKmsWrapper:
    """KEK backed by AWS KMS. Requires the optional ``boto3`` dependency."""

    def __init__(
        self,
        key_id: str,
        region: str | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        if not key_id:
            raise CredentialConfigurationError("CREDENTIAL_KMS_KEY_ID must not be empty")
        self._key_id = key_id
        self._region = region
        self._client = client
        self.key_id = f"kms:{key_id}"

    def _kms(self) -> Any:
        if self._client is None:
            try:
                import boto3  # type: ignore[import-not-found]
            except ImportError as exc:
                raise CredentialConfigurationError(
                    "CREDENTIAL_KMS_KEY_ID requires the optional boto3 package"
                ) from exc
            self._client = boto3.client("kms", region_name=self._region)
        return self._client

    def wrap(
        self,
        data_key: bytes,
        *,
        context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"KeyId": self._key_id, "Plaintext": data_key}
        if context:
            kwargs["EncryptionContext"] = dict(context)
        response = self._kms().encrypt(**kwargs)
        blob = response["CiphertextBlob"]
        if not isinstance(blob, (bytes, bytearray)):
            raise CredentialCryptoError("KMS Encrypt returned an unexpected ciphertext")
        return {
            "wrap": "aws-kms",
            "kms_key_id": self._key_id,
            "ciphertext_blob": _b64e(bytes(blob)),
        }

    def unwrap(
        self,
        wrapped: dict[str, Any],
        *,
        context: dict[str, str] | None = None,
    ) -> bytes:
        if wrapped.get("wrap") != "aws-kms":
            raise CredentialDecryptionError("unsupported KEK wrap format")
        wrapped_key_id = wrapped.get("kms_key_id")
        if wrapped_key_id is not None and str(wrapped_key_id) != self._key_id:
            raise CredentialDecryptionError(
                "stored credential was wrapped with a different KMS key"
            )
        kwargs: dict[str, Any] = {
            "KeyId": self._key_id,
            "CiphertextBlob": _b64d(str(wrapped["ciphertext_blob"])),
        }
        if context:
            kwargs["EncryptionContext"] = dict(context)
        try:
            response = self._kms().decrypt(**kwargs)
            plaintext = response["Plaintext"]
        except CredentialDecryptionError:
            raise
        except Exception as exc:
            raise CredentialDecryptionError("KMS credential decryption failed") from exc
        if not isinstance(plaintext, (bytes, bytearray)):
            raise CredentialDecryptionError("KMS Decrypt returned an unexpected plaintext")
        return bytes(plaintext)


def generate_kek_file(path: str | Path) -> bytes:
    """Create a new random 256-bit KEK file with owner-only permissions.

    Refuses to follow symlinks or overwrite an existing path so a malicious
    link cannot redirect KEK material to another location.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = secrets.token_bytes(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, key)
        os.fsync(fd)
    finally:
        os.close(fd)
    return key


def get_key_wrapper(
    *,
    kek_file: str | None,
    kms_key_id: str | None,
    kms_region: str | None = None,
    kms_client: Any | None = None,
) -> KeyWrapper | None:
    """Resolve the configured KEK wrapper, or ``None`` when unset."""
    if kek_file and kms_key_id:
        raise CredentialConfigurationError(
            "configure either CREDENTIAL_KEK_FILE or CREDENTIAL_KMS_KEY_ID, not both"
        )
    if kms_key_id:
        return AwsKmsWrapper(kms_key_id, kms_region, client=kms_client)
    if kek_file:
        return FileKekWrapper(kek_file)
    return None


def encrypt_credential(
    wrapper: KeyWrapper,
    plaintext: str,
    *,
    credential_name: str = "",
) -> dict[str, Any]:
    """Encrypt a credential value with a fresh data key wrapped by ``wrapper``.

    ``credential_name`` is authenticated in the data-key wrap context and in
    the sealed payload so an envelope cannot be moved between records.
    """
    context = credential_context(credential_name, wrapper.key_id)
    data_key = secrets.token_bytes(32)
    wrapped_key = wrapper.wrap(data_key, context=context)
    sealed = _seal(data_key, plaintext.encode("utf-8"), context=context)
    envelope: dict[str, Any] = {
        "v": 1,
        "alg": "envelope-hmac-sha256-ctr",
        "key_id": wrapper.key_id,
        "wrapped_key": wrapped_key,
        "sealed": sealed,
    }
    if credential_name:
        envelope["credential_name"] = credential_name
    return envelope


def decrypt_credential(
    wrapper: KeyWrapper,
    envelope: dict[str, Any],
    *,
    credential_name: str = "",
) -> str:
    """Decrypt an envelope produced by :func:`encrypt_credential`."""
    if not isinstance(envelope, dict) or envelope.get("v") != 1:
        raise CredentialDecryptionError("unsupported credential envelope")
    if envelope.get("key_id") != wrapper.key_id:
        raise CredentialDecryptionError("stored credential was encrypted with a different KEK")
    stored_name = envelope.get("credential_name")
    if stored_name is not None and str(stored_name) != credential_name:
        raise CredentialDecryptionError(
            "stored credential envelope is bound to a different credential name"
        )
    wrapped_key = envelope.get("wrapped_key")
    sealed = envelope.get("sealed")
    if not isinstance(wrapped_key, dict) or not isinstance(sealed, dict):
        raise CredentialDecryptionError("malformed credential envelope")
    context = credential_context(credential_name, wrapper.key_id)
    try:
        data_key = wrapper.unwrap(wrapped_key, context=context)
    except CredentialCryptoError:
        raise
    except Exception as exc:
        raise CredentialDecryptionError("credential key unwrap failed") from exc
    plaintext = _open(data_key, sealed, context=context)
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover - our own ciphertext
        raise CredentialDecryptionError("decrypted credential is not valid UTF-8") from exc
