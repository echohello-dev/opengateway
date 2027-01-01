"""Provider credential resolution service.

Precedence for provider dispatch is:
1. workload identity principal (no fallback to stored/environment on failure),
2. provider key pool entry (store-over-environment per entry),
3. primary stored credential for the provider,
4. environment variable of the same name.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opengateway.config import Settings, get_settings
from opengateway.credentials.crypto import (
    CredentialConfigurationError,
    CredentialCryptoError,
    KeyWrapper,
    decrypt_credential,
    encrypt_credential,
    get_key_wrapper,
    is_legacy_envelope,
    reseal_credential,
)
from opengateway.credentials.models import (
    CREDENTIAL_KINDS,
    PRIMARY_PROVIDER_CREDENTIALS,
    PROVIDER_CREDENTIAL_SPECS,
    SUPPORTED_PROVIDERS,
    CredentialSummary,
    KeyPool,
    KeyPoolEntry,
    ProviderCredentialSpec,
    ResolvedCredential,
    WorkloadIdentityPrincipal,
    credential_spec,
    default_kind_for,
    provider_from_module,
    validate_credential_name,
    validate_provider,
    validate_workload_identities,
)
from opengateway.credentials.pools import (
    KeyPoolConfigurationError,
    KeyPoolManager,
    get_pool_manager,
    load_key_pools,
)
from opengateway.credentials.store import (
    CredentialStoreError,
    EncryptedFileCredentialStore,
    StoredCredentialRecord,
)
from opengateway.credentials.workload import (
    WorkloadIdentityExchangeError,
    exchange_workload_identity,
)
from opengateway.errors import (
    ProviderCredentialError,
    WorkloadIdentityError,
)
from opengateway.hotpath import (
    hotpath_generation,
    invalidate_hotpath_caches,
    register_invalidator,
)
from opengateway.providers.registry import HOSTED_BASE_URLS, hosted_name

_KEY_POOLS_CACHE_LOCK = threading.Lock()
_KEY_POOLS_CACHE: dict[tuple[int, int], tuple[Settings, list[KeyPool]]] = {}


def _clear_key_pools_cache() -> None:
    with _KEY_POOLS_CACHE_LOCK:
        _KEY_POOLS_CACHE.clear()


def _validate_base_url(url: str, settings: Settings) -> str:
    from opengateway.outbound import validate_provider_base_url

    return validate_provider_base_url(url, settings)


class CredentialValidationError(ValueError):
    """A save/update request failed credential validation."""


@dataclass(frozen=True, slots=True)
class ResolvedDispatch:
    """Provider dispatch credential and its source (value is redacted in repr)."""

    api_key: str
    base_url: str | None
    source: str
    pool_provider: str | None = None
    pool_entry_id: str | None = None

    def __repr__(self) -> str:
        return (
            f"ResolvedDispatch(source={self.source!r}, "
            f"pool_provider={self.pool_provider!r}, "
            f"pool_entry_id={self.pool_entry_id!r}, api_key=<redacted>)"
        )


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _dotenv_values() -> dict[str, str | None]:
    try:
        from dotenv import dotenv_values

        values = dotenv_values(".env")
    except Exception:  # pragma: no cover - defensive
        return {}
    return {str(k): v for k, v in values.items()}


class CredentialService:
    """Store, list and resolve provider credentials for one settings snapshot."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: EncryptedFileCredentialStore | None = None,
        wrapper: KeyWrapper | None = None,
        pool_manager: KeyPoolManager | None = None,
        kms_client: Any | None = None,
        _wrapper_resolved: bool = False,
    ) -> None:
        self.settings = settings
        self.store = store or EncryptedFileCredentialStore(settings.credential_store_path)
        self.pool_manager = pool_manager or get_pool_manager()
        self._wrapper = wrapper
        self._wrapper_resolved = _wrapper_resolved or wrapper is not None
        self._kms_client = kms_client

    # ── KEK wrapper ──────────────────────────────────────────────────────

    def key_wrapper(self) -> KeyWrapper | None:
        if not self._wrapper_resolved:
            self._wrapper = get_key_wrapper(
                kek_file=self.settings.credential_kek_file,
                kms_key_id=self.settings.credential_kms_key_id,
                kms_region=self.settings.credential_kms_region,
                kms_client=self._kms_client,
                previous_kek_file=self.settings.credential_kek_file_previous,
                previous_kms_key_id=self.settings.credential_kms_key_id_previous,
            )
            self._wrapper_resolved = True
        return self._wrapper

    def _require_wrapper(self) -> KeyWrapper:
        wrapper = self.key_wrapper()
        if wrapper is None:
            raise CredentialConfigurationError(
                "configure CREDENTIAL_KEK_FILE or CREDENTIAL_KMS_KEY_ID to store credentials"
            )
        return wrapper

    # ── Environment lookup ───────────────────────────────────────────────

    def _environment_value(self, name: str) -> str | None:
        field_name = name.lower()
        if hasattr(self.settings, field_name):
            value = getattr(self.settings, field_name, None)
            if value is not None and str(value) != "":
                return str(value)
        env_value = os.environ.get(name)
        if env_value:
            return env_value
        dotenv_value = _dotenv_values().get(name)
        if dotenv_value:
            return dotenv_value
        return None

    def _credential_payload(self, record: StoredCredentialRecord) -> dict[str, Any]:
        wrapper = self.key_wrapper()
        if wrapper is None:
            raise CredentialConfigurationError(
                "configure CREDENTIAL_KEK_FILE or CREDENTIAL_KMS_KEY_ID to read stored credentials"
            )
        plaintext = decrypt_credential(wrapper, record.envelope, credential_name=record.name)
        try:
            payload = json.loads(plaintext)
        except json.JSONDecodeError as exc:
            raise CredentialCryptoError("stored credential payload is not valid JSON") from exc
        if isinstance(payload, str):
            return {"value": payload, "companion": {}}
        if not isinstance(payload, dict) or not isinstance(payload.get("value"), str):
            raise CredentialCryptoError("stored credential payload is malformed")
        companion = payload.get("companion") or {}
        if not isinstance(companion, dict):
            raise CredentialCryptoError("stored credential companion settings are malformed")
        return {"value": payload["value"], "companion": companion}

    # ── Listing and metadata ─────────────────────────────────────────────

    def _source_for(self, name: str, stored: StoredCredentialRecord | None) -> str:
        if stored is not None:
            return "store"
        if self._environment_value(name) is not None:
            return "environment"
        return "unset"

    def list_credentials(self) -> list[CredentialSummary]:
        stored = {record.name: record for record in self.store.list_records()}
        known: dict[str, ProviderCredentialSpec] = {}
        for specs in PROVIDER_CREDENTIAL_SPECS.values():
            for spec_item in specs:
                known[spec_item.name] = spec_item
        names = sorted(set(known) | set(stored))
        summaries: list[CredentialSummary] = []
        for name in names:
            record = stored.get(name)
            spec_lookup = known.get(name)
            if record is not None:
                provider = record.provider
                kind = record.kind
            elif spec_lookup is not None:
                provider = spec_lookup.provider
                kind = spec_lookup.kind
            else:  # pragma: no cover - names always come from one of the two maps
                continue
            summaries.append(
                CredentialSummary(
                    name=name,
                    provider=provider,
                    kind=kind,  # type: ignore[arg-type]
                    source=self._source_for(name, record),  # type: ignore[arg-type]
                    updated_at=record.updated_at if record is not None else None,
                    companion_keys=record.companion_keys if record is not None else (),
                )
            )
        summaries.sort(key=lambda item: (item.provider, item.name))
        return summaries

    def get_credential(self, name: str) -> CredentialSummary | None:
        for summary in self.list_credentials():
            if summary.name == name:
                return summary
        return None

    def provider_specs(self) -> list[dict[str, Any]]:
        return [
            {
                "provider": provider,
                "credentials": [
                    {
                        "name": spec.name,
                        "kind": spec.kind,
                        "description": spec.description,
                    }
                    for spec in specs
                ],
            }
            for provider, specs in PROVIDER_CREDENTIAL_SPECS.items()
        ]

    # ── Save/delete ──────────────────────────────────────────────────────

    def save_credential(
        self,
        *,
        name: str,
        provider: str,
        kind: str | None = None,
        value: str,
        companion: dict[str, str] | None = None,
    ) -> CredentialSummary:
        try:
            validated_name = validate_credential_name(name)
            validated_provider = validate_provider(provider)
        except ValueError as exc:
            raise CredentialValidationError(str(exc)) from exc
        if validated_provider not in SUPPORTED_PROVIDERS:
            raise CredentialValidationError(
                f"unsupported provider: {validated_provider}; "
                f"supported providers are {', '.join(SUPPORTED_PROVIDERS)}"
            )
        spec = credential_spec(validated_provider, validated_name)
        if kind is None:
            inferred = default_kind_for(validated_provider, validated_name)
            if inferred is None:
                raise CredentialValidationError(
                    "kind is required for credentials not in the provider environment table"
                )
            kind = inferred
        if kind not in CREDENTIAL_KINDS:
            raise CredentialValidationError(
                f"invalid credential kind: {kind}; expected one of {', '.join(CREDENTIAL_KINDS)}"
            )
        if spec is not None and spec.kind != kind:
            raise CredentialValidationError(
                f"{validated_name} must use kind {spec.kind}, not {kind}"
            )
        if not isinstance(value, str) or value == "":
            raise CredentialValidationError("credential value must be a non-empty string")
        cleaned_companion: dict[str, str] = {}
        if companion is not None:
            if not isinstance(companion, dict):
                raise CredentialValidationError("companion settings must be an object")
            for key, setting in companion.items():
                if not isinstance(key, str) or not key.strip():
                    raise CredentialValidationError("companion setting names must be strings")
                if not isinstance(setting, str):
                    raise CredentialValidationError("companion setting values must be strings")
                cleaned_companion[key.strip()] = setting
        wrapper = self._require_wrapper()
        payload = json.dumps(
            {"value": value, "companion": cleaned_companion},
            sort_keys=True,
        )
        envelope = encrypt_credential(wrapper, payload, credential_name=validated_name)
        existing = self.store.get_record(validated_name)
        now = _now_iso()
        record = StoredCredentialRecord(
            name=validated_name,
            provider=validated_provider,
            kind=kind,
            envelope=envelope,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
            companion_keys=tuple(sorted(cleaned_companion)),
        )
        self.store.put_record(record)
        _clear_key_pools_cache()
        invalidate_hotpath_caches()
        return CredentialSummary(
            name=validated_name,
            provider=validated_provider,
            kind=kind,  # type: ignore[arg-type]
            source="store",
            updated_at=now,
            companion_keys=record.companion_keys,
        )

    def delete_credential(self, name: str) -> bool:
        deleted = self.store.delete_record(name)
        _clear_key_pools_cache()
        invalidate_hotpath_caches()
        return deleted

    def reseal_credentials(self, *, force: bool = False) -> dict[str, Any]:
        """Re-encrypt stored envelopes to the current AEAD format and primary KEK.

        Records already using the current format and KEK are skipped unless
        ``force`` is true. The rewrite is atomic: a failure on any record
        leaves the store file untouched.
        """
        wrapper = self._require_wrapper()
        now = _now_iso()

        def _transform(record: StoredCredentialRecord) -> StoredCredentialRecord:
            needs_reseal = (
                force
                or is_legacy_envelope(record.envelope)
                or record.envelope.get("key_id") != wrapper.key_id
            )
            if not needs_reseal:
                return record
            envelope = reseal_credential(wrapper, record.envelope, credential_name=record.name)
            return StoredCredentialRecord(
                name=record.name,
                provider=record.provider,
                kind=record.kind,
                envelope=envelope,
                created_at=record.created_at,
                updated_at=now,
                companion_keys=record.companion_keys,
            )

        resealed = self.store.transform_records(_transform)
        records = self.store.list_records()
        remaining = sum(
            1
            for record in records
            if is_legacy_envelope(record.envelope)
            or record.envelope.get("key_id") != wrapper.key_id
        )
        return {
            "resealed": resealed,
            "total": len(records),
            "remaining_legacy": remaining,
            "key_id": wrapper.key_id,
        }

    # ── Resolution ───────────────────────────────────────────────────────

    def resolve_credential(self, name: str) -> ResolvedCredential | None:
        record = self.store.get_record(name)
        if record is not None:
            payload = self._credential_payload(record)
            return ResolvedCredential(name=name, value=payload["value"], source="store")
        env_value = self._environment_value(name)
        if env_value is not None:
            return ResolvedCredential(name=name, value=env_value, source="environment")
        return None

    def has_credential(self, name: str) -> bool:
        try:
            if self.store.get_record(name) is not None:
                return True
        except CredentialStoreError:
            return False
        return self._environment_value(name) is not None

    def resolve_companion(
        self,
        provider: str,
        setting: str,
    ) -> ResolvedCredential | None:
        """Resolve a companion setting: stored credential > attached > env."""
        record = self.store.get_record(setting)
        if record is not None:
            payload = self._credential_payload(record)
            return ResolvedCredential(name=setting, value=payload["value"], source="store")
        for stored in self.store.list_records():
            if stored.provider != provider or not stored.companion_keys:
                continue
            if setting in stored.companion_keys:
                payload = self._credential_payload(stored)
                value = payload["companion"].get(setting)
                if isinstance(value, str):
                    return ResolvedCredential(name=setting, value=value, source="store")
        env_value = self._environment_value(setting)
        if env_value is not None:
            return ResolvedCredential(name=setting, value=env_value, source="environment")
        return None

    # ── Pools and workload identity ──────────────────────────────────────

    def key_pools(self) -> list[KeyPool]:
        key = (id(self.settings), hotpath_generation())
        with _KEY_POOLS_CACHE_LOCK:
            cached = _KEY_POOLS_CACHE.get(key)
            if cached is not None and cached[0] is self.settings:
                return cached[1]
        try:
            pools = load_key_pools(
                inline=self.settings.provider_key_pools,
                file_path=self.settings.provider_key_pools_file,
            )
        except KeyPoolConfigurationError as exc:
            raise CredentialConfigurationError(str(exc)) from exc
        with _KEY_POOLS_CACHE_LOCK:
            if len(_KEY_POOLS_CACHE) >= 8:
                _KEY_POOLS_CACHE.clear()
            _KEY_POOLS_CACHE[key] = (self.settings, pools)
        return pools

    def find_pool(self, provider: str) -> KeyPool | None:
        for pool in self.key_pools():
            if pool.provider == provider:
                return pool
        return None

    def _principal_for(self, provider: str) -> WorkloadIdentityPrincipal | None:
        try:
            principals = validate_workload_identities(list(self.settings.workload_identities))
        except ValueError as exc:
            raise CredentialConfigurationError(str(exc)) from exc
        for principal in principals:
            if principal.provider == provider:
                return principal
        return None

    def _base_url_for(self, provider_module: str, provider: str) -> str | None:
        if name := hosted_name(provider_module):
            # Without this a hosted key would reach the OpenAI default host.
            entry = self.settings.hosted_providers.get(name)
            if entry is not None and entry.base_url:
                return _validate_base_url(str(entry.base_url).rstrip("/"), self.settings)
            return HOSTED_BASE_URLS.get(name)
        base_name = None
        if provider_module in {
            "opengateway.providers.openai",
            "openai",
        }:
            base_name = "OPENAI_BASE_URL"
        elif provider_module in {
            "opengateway.providers.anthropic",
            "anthropic",
        }:
            base_name = "ANTHROPIC_BASE_URL"
        if base_name is not None:
            resolved = self.resolve_companion(provider, base_name)
            if resolved is not None:
                return _validate_base_url(resolved.value, self.settings)
        field = f"{provider}_base_url"
        if hasattr(self.settings, field):
            value = getattr(self.settings, field, None)
            if value:
                return _validate_base_url(str(value), self.settings)
        return None

    def _resolve_primary(self, provider_module: str, provider: str) -> ResolvedCredential | None:
        name = PRIMARY_PROVIDER_CREDENTIALS.get(provider)
        if name is not None:
            try:
                resolved = self.resolve_credential(name)
            except (CredentialCryptoError, CredentialStoreError) as exc:
                raise ProviderCredentialError(provider_module, str(exc)) from exc
            if resolved is not None:
                return resolved
            # A stored custom slot/key for a known provider may also act as
            # the provider fallback when the canonical env name is unset.
        try:
            records = self.store.list_records()
        except CredentialStoreError as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        for record in records:
            if record.provider != provider or record.kind not in {"key", "bearer-token", "slot"}:
                continue
            try:
                payload = self._credential_payload(record)
            except CredentialCryptoError as exc:
                raise ProviderCredentialError(provider_module, str(exc)) from exc
            return ResolvedCredential(
                name=record.name,
                value=payload["value"],
                source="store",
            )
        return None

    def resolve_provider_credential(
        self,
        provider_module: str,
        *,
        workspace_id: str | None = None,
        advance: bool = True,
        affinity_key: str | None = None,
    ) -> ResolvedDispatch | None:
        """Resolve dispatch credentials with principal > pool > store > env precedence."""
        provider = provider_from_module(provider_module)
        try:
            base_url = self._base_url_for(provider_module, provider)
        except (CredentialCryptoError, CredentialStoreError) as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        try:
            principal = self._principal_for(provider)
        except CredentialConfigurationError as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        if principal is not None:
            try:
                credential = exchange_workload_identity(principal)
            except WorkloadIdentityExchangeError as exc:
                raise WorkloadIdentityError(provider_module, str(exc)) from exc
            return ResolvedDispatch(
                api_key=credential.as_provider_key(),
                base_url=base_url,
                source="workload_identity",
            )
        try:
            pool = self.find_pool(provider)
        except CredentialConfigurationError as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        if pool is not None:
            try:
                entry: KeyPoolEntry | None = self.pool_manager.select(
                    pool,
                    workspace_id=workspace_id,
                    credential_available=self.has_credential,
                    advance=advance,
                    affinity_key=affinity_key,
                )
            except CredentialStoreError as exc:
                raise ProviderCredentialError(provider_module, str(exc)) from exc
            if entry is None:
                return None
            try:
                resolved = self.resolve_credential(entry.credential)
            except (CredentialCryptoError, CredentialStoreError) as exc:
                raise ProviderCredentialError(provider_module, str(exc)) from exc
            if resolved is None:
                return None
            return ResolvedDispatch(
                api_key=resolved.value,
                base_url=base_url,
                source=resolved.source,
                pool_provider=pool.provider,
                pool_entry_id=entry.id,
            )
        resolved = self._resolve_primary(provider_module, provider)
        if resolved is None:
            return None
        return ResolvedDispatch(
            api_key=resolved.value,
            base_url=base_url,
            source=resolved.source,
        )

    def preflight_provider_credential(
        self,
        provider_module: str,
        *,
        workspace_id: str | None = None,
    ) -> str | None:
        """Side-effect-free check used before committing to an SSE response."""
        provider = provider_from_module(provider_module)
        try:
            principal = self._principal_for(provider)
        except CredentialConfigurationError as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        if principal is not None:
            try:
                credential = exchange_workload_identity(principal)
            except WorkloadIdentityExchangeError as exc:
                raise WorkloadIdentityError(provider_module, str(exc)) from exc
            return credential.as_provider_key()
        try:
            pool = self.find_pool(provider)
        except CredentialConfigurationError as exc:
            raise ProviderCredentialError(provider_module, str(exc)) from exc
        if pool is not None:
            try:
                has_entry = self.pool_manager.has_eligible(
                    pool,
                    workspace_id=workspace_id,
                    credential_available=self.has_credential,
                )
            except CredentialStoreError as exc:
                raise ProviderCredentialError(provider_module, str(exc)) from exc
            return "configured" if has_entry else None
        resolved = self._resolve_primary(provider_module, provider)
        return resolved.value if resolved is not None else None

    def report_pool_failure(
        self,
        provider: str,
        entry_id: str,
        *,
        retryable: bool,
        affinity_key: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        pool = self.find_pool(provider)
        if pool is not None:
            self.pool_manager.record_failure(
                pool,
                entry_id,
                retryable=retryable,
                affinity_key=affinity_key,
                workspace_id=workspace_id,
            )

    def report_pool_success(
        self,
        provider: str,
        entry_id: str,
        *,
        affinity_key: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        pool = self.find_pool(provider)
        if pool is not None:
            self.pool_manager.record_success(
                pool,
                entry_id,
                affinity_key=affinity_key,
                workspace_id=workspace_id,
            )

    def pool_has_eligible_other(
        self,
        provider: str,
        *,
        workspace_id: str | None,
        exclude_ids: set[str],
    ) -> bool:
        pool = self.find_pool(provider)
        if pool is None:
            return False
        return self.pool_manager.has_eligible(
            pool,
            workspace_id=workspace_id,
            credential_available=self.has_credential,
            exclude_ids=exclude_ids,
        )

    def key_pool_snapshots(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        return self.pool_manager.snapshot(self.key_pools(), workspace_id=workspace_id)

    def workload_identity_summaries(self) -> list[dict[str, Any]]:
        try:
            principals = validate_workload_identities(list(self.settings.workload_identities))
        except ValueError as exc:
            raise CredentialConfigurationError(str(exc)) from exc
        return [
            {
                "id": principal.id,
                "provider": principal.provider,
                "token_file": principal.token_file,
                "audience": principal.audience,
                "role_arn": principal.role_arn,
                "exchange_url": principal.exchange_url,
                "region": principal.region,
                "project": principal.project,
            }
            for principal in principals
        ]


def get_credential_service() -> CredentialService:
    return CredentialService(get_settings())


def resolve_provider_credential(
    provider_module: str,
    *,
    workspace_id: str | None = None,
    advance: bool = True,
    affinity_key: str | None = None,
) -> ResolvedDispatch | None:
    return get_credential_service().resolve_provider_credential(
        provider_module,
        workspace_id=workspace_id,
        advance=advance,
        affinity_key=affinity_key,
    )


def resolve_provider_base_url(provider_module: str) -> str | None:
    service = get_credential_service()
    provider = provider_from_module(provider_module)
    return service._base_url_for(provider_module, provider)


register_invalidator(_clear_key_pools_cache)
