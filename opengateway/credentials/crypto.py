"""Envelope encryption for stored provider credentials.

Credentials are encrypted at rest with a random 256-bit data key per
record. The data key is wrapped by the configured key-encryption key
(KEK): either a file on a shared volume hold-out path (``CREDENTIAL_KEK_FILE``)
or an AWS KMS key (``CREDENTIAL_KMS_KEY_ID``).

New envelopes use AES-256-GCM via the vetted ``cryptography`` library with a
fresh random 96-bit nonce per seal, a 128-bit authentication tag, and the
credential name + KEK id as authenticated associated data (AAD). The envelope
format is versioned (``v: 2``). Legacy v1 envelopes produced by the previous
HMAC-SHA256 counter-mode construction remain decryptable for migration and are
re-sealed to v2 via :func:`reseal_credential` / the credential service reseal
path.

Security properties:
- unique 96-bit random nonce per seal under a per-record random data key;
- standard AES-256-GCM authentication (tamper and wrong-key detection);
- the credential name and KEK id are bound as AAD (KMS ``EncryptionContext`` +
  explicit ``KeyId`` for KMS), so envelopes cannot be swapped between records;
- KEK rotation can supply a previous KEK for decryption while new writes use
  the current primary KEK.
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

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVELOPE_VERSION = 2
SEALED_VERSION = 2
AEAD_ALGORITHM = "aes-256-gcm"
LEGACY_SEALED_VERSION = 1
LEGACY_ENVELOPE_VERSION = 1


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


def _aead_key(key_material: bytes) -> bytes:
    return hashlib.sha256(b"opengateway-credential-aead-v2\x00" + key_material).digest()


def _context_bytes(context: dict[str, str] | None) -> bytes:
    if not context:
        return b""
    return json.dumps(context, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _seal(
    key_material: bytes,
    plaintext: bytes,
    *,
    context: dict[str, str] | None = None,
) -> dict[str, Any]:
    nonce = secrets.token_bytes(12)
    aad = _context_bytes(context)
    combined = AESGCM(_aead_key(key_material)).encrypt(nonce, plaintext, aad)
    ciphertext, tag = combined[:-16], combined[-16:]
    return {
        "v": SEALED_VERSION,
        "alg": AEAD_ALGORITHM,
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
        "tag": _b64e(tag),
    }


# ── Legacy v1 construction (decrypt/migration only) ─────────────────────────


def _derive_legacy_keys(key_material: bytes) -> tuple[bytes, bytes]:
    master = hashlib.sha256(b"opengateway-credential-kek-v1\x00" + key_material).digest()
    enc_key = hmac.new(master, b"encryption", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"authentication", hashlib.sha256).digest()
    return enc_key, mac_key


def _legacy_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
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


def _legacy_tag_payload(aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return b"ogenc1\x00" + len(aad).to_bytes(4, "big") + aad + nonce + ciphertext


def _seal_legacy_v1(
    key_material: bytes,
    plaintext: bytes,
    *,
    context: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Produce a legacy v1 sealed payload (used only to build migration fixtures)."""
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_legacy_keys(key_material)
    stream = _legacy_keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream, strict=True))
    aad = _context_bytes(context)
    tag = hmac.new(
        mac_key,
        _legacy_tag_payload(aad, nonce, ciphertext),
        hashlib.sha256,
    ).digest()
    return {
        "v": LEGACY_SEALED_VERSION,
        "alg": "hmac-sha256-ctr+hmac-sha256",
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
        "tag": _b64e(tag),
    }


def _open_legacy_v1(
    key_material: bytes,
    sealed: dict[str, Any],
    *,
    context: dict[str, str] | None = None,
) -> bytes:
    nonce = _b64d(str(sealed.get("nonce", "")))
    if len(nonce) != 16:
        raise CredentialDecryptionError("malformed encrypted credential nonce")
    ciphertext = _b64d(str(sealed.get("ciphertext", "")))
    tag = _b64d(str(sealed.get("tag", "")))
    enc_key, mac_key = _derive_legacy_keys(key_material)
    aad = _context_bytes(context)
    expected = hmac.new(
        mac_key,
        _legacy_tag_payload(aad, nonce, ciphertext),
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(expected, tag):
        raise CredentialDecryptionError("credential decryption failed: key mismatch or tamper")
    stream = _legacy_keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))


def _open(
    key_material: bytes,
    sealed: dict[str, Any],
    *,
    context: dict[str, str] | None = None,
) -> bytes:
    version = sealed.get("v")
    if version == LEGACY_SEALED_VERSION:
        return _open_legacy_v1(key_material, sealed, context=context)
    if version != SEALED_VERSION:
        raise CredentialDecryptionError("unsupported encrypted credential version")
    if sealed.get("alg") not in (None, AEAD_ALGORITHM):
        raise CredentialDecryptionError("unsupported encrypted credential algorithm")
    nonce = _b64d(str(sealed.get("nonce", "")))
    if len(nonce) != 12:
        raise CredentialDecryptionError("malformed encrypted credential nonce")
    ciphertext = _b64d(str(sealed.get("ciphertext", "")))
    tag = _b64d(str(sealed.get("tag", "")))
    if len(tag) != 16:
        raise CredentialDecryptionError("malformed encrypted credential tag")
    aad = _context_bytes(context)
    try:
        return AESGCM(_aead_key(key_material)).decrypt(nonce, ciphertext + tag, aad)
    except InvalidTag as exc:
        raise CredentialDecryptionError(
            "credential decryption failed: key mismatch or tamper"
        ) from exc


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


class RotatingKeyWrapper:
    """Primary KEK for new writes plus previous KEYs accepted for reads."""

    def __init__(
        self,
        primary: KeyWrapper,
        previous: list[KeyWrapper] | None = None,
    ) -> None:
        self.primary = primary
        self.key_id = primary.key_id
        self.wrappers: list[KeyWrapper] = [primary, *(previous or [])]

    def wrapper_for(self, key_id: str) -> KeyWrapper | None:
        for candidate in self.wrappers:
            if candidate.key_id == key_id:
                return candidate
        return None

    def wrap(
        self,
        data_key: bytes,
        *,
        context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return self.primary.wrap(data_key, context=context)

    def unwrap(
        self,
        wrapped: dict[str, Any],
        *,
        context: dict[str, str] | None = None,
    ) -> bytes:
        last_error: Exception | None = None
        for candidate in self.wrappers:
            try:
                return candidate.unwrap(wrapped, context=context)
            except CredentialCryptoError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise CredentialDecryptionError("unsupported KEK wrap format")


def _wrapper_for_key_id(wrapper: KeyWrapper, key_id: str) -> KeyWrapper | None:
    if isinstance(wrapper, RotatingKeyWrapper):
        return wrapper.wrapper_for(key_id)
    if wrapper.key_id == key_id:
        return wrapper
    return None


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
    previous_kek_file: str | None = None,
    previous_kms_key_id: str | None = None,
) -> KeyWrapper | None:
    """Resolve the configured KEK wrapper, or ``None`` when unset."""
    if kek_file and kms_key_id:
        raise CredentialConfigurationError(
            "configure either CREDENTIAL_KEK_FILE or CREDENTIAL_KMS_KEY_ID, not both"
        )
    if previous_kek_file and previous_kms_key_id:
        raise CredentialConfigurationError(
            "configure either CREDENTIAL_KEK_FILE_PREVIOUS or "
            "CREDENTIAL_KMS_KEY_ID_PREVIOUS, not both"
        )
    primary: KeyWrapper | None
    if kms_key_id:
        primary = AwsKmsWrapper(kms_key_id, kms_region, client=kms_client)
    elif kek_file:
        primary = FileKekWrapper(kek_file)
    else:
        primary = None
    previous: list[KeyWrapper] = []
    if previous_kms_key_id:
        if not kms_key_id:
            raise CredentialConfigurationError(
                "CREDENTIAL_KMS_KEY_ID_PREVIOUS requires CREDENTIAL_KMS_KEY_ID"
            )
        previous.append(AwsKmsWrapper(previous_kms_key_id, kms_region, client=kms_client))
    if previous_kek_file:
        if not kek_file:
            raise CredentialConfigurationError(
                "CREDENTIAL_KEK_FILE_PREVIOUS requires CREDENTIAL_KEK_FILE"
            )
        previous.append(FileKekWrapper(previous_kek_file))
    if primary is None:
        return None
    if not previous:
        return primary
    return RotatingKeyWrapper(primary, previous)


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
        "v": ENVELOPE_VERSION,
        "alg": "envelope-aes-256-gcm",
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
    """Decrypt an envelope produced by :func:`encrypt_credential`.

    Accepts current v2 envelopes and legacy v1 envelopes for migration.
    """
    if not isinstance(envelope, dict) or envelope.get("v") not in (
        ENVELOPE_VERSION,
        LEGACY_ENVELOPE_VERSION,
    ):
        raise CredentialDecryptionError("unsupported credential envelope")
    envelope_key_id = envelope.get("key_id")
    if not isinstance(envelope_key_id, str) or not envelope_key_id:
        raise CredentialDecryptionError("malformed credential envelope")
    selected = _wrapper_for_key_id(wrapper, envelope_key_id)
    if selected is None:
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
    context = credential_context(credential_name, envelope_key_id)
    try:
        data_key = selected.unwrap(wrapped_key, context=context)
    except CredentialCryptoError:
        raise
    except Exception as exc:
        raise CredentialDecryptionError("credential key unwrap failed") from exc
    plaintext = _open(data_key, sealed, context=context)
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover - our own ciphertext
        raise CredentialDecryptionError("decrypted credential is not valid UTF-8") from exc


def is_legacy_envelope(envelope: dict[str, Any]) -> bool:
    if not isinstance(envelope, dict):
        return True
    sealed = envelope.get("sealed")
    return (
        envelope.get("v") != ENVELOPE_VERSION
        or not isinstance(sealed, dict)
        or (sealed.get("v") != SEALED_VERSION)
    )


def reseal_credential(
    wrapper: KeyWrapper,
    envelope: dict[str, Any],
    *,
    credential_name: str = "",
) -> dict[str, Any]:
    """Decrypt an envelope and re-encrypt it with the wrapper's primary KEK/format."""
    plaintext = decrypt_credential(wrapper, envelope, credential_name=credential_name)
    return encrypt_credential(wrapper, plaintext, credential_name=credential_name)
