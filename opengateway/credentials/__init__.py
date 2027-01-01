"""Encrypted provider credential store, key pools and workload identity."""

from __future__ import annotations

from opengateway.credentials.crypto import (
    AwsKmsWrapper,
    CredentialConfigurationError,
    CredentialCryptoError,
    CredentialDecryptionError,
    DerivedKekWrapper,
    FileKekWrapper,
    decrypt_credential,
    encrypt_credential,
    generate_kek_file,
    get_key_wrapper,
)
from opengateway.credentials.models import (
    CREDENTIAL_KINDS,
    PROVIDER_CREDENTIAL_SPECS,
    SUPPORTED_PROVIDERS,
    CredentialKind,
    CredentialSummary,
    KeyPool,
    KeyPoolEntry,
    ProviderCredentialSpec,
    ResolvedCredential,
    WorkloadIdentityPrincipal,
)
from opengateway.credentials.pools import (
    KeyPoolConfigurationError,
    KeyPoolManager,
    get_pool_manager,
    load_key_pools,
    parse_key_pools_text,
    reset_pool_manager,
)
from opengateway.credentials.store import (
    CredentialStoreError,
    EncryptedFileCredentialStore,
    StoredCredentialRecord,
)
from opengateway.credentials.workload import (
    WorkloadCredential,
    WorkloadIdentityExchangeError,
    exchange_workload_identity,
    reset_workload_cache,
)

__all__ = [
    "AwsKmsWrapper",
    "CREDENTIAL_KINDS",
    "CredentialConfigurationError",
    "CredentialCryptoError",
    "CredentialDecryptionError",
    "CredentialKind",
    "CredentialStoreError",
    "CredentialSummary",
    "DerivedKekWrapper",
    "EncryptedFileCredentialStore",
    "FileKekWrapper",
    "KeyPool",
    "KeyPoolConfigurationError",
    "KeyPoolEntry",
    "KeyPoolManager",
    "PROVIDER_CREDENTIAL_SPECS",
    "ProviderCredentialSpec",
    "ResolvedCredential",
    "SUPPORTED_PROVIDERS",
    "StoredCredentialRecord",
    "WorkloadCredential",
    "WorkloadIdentityExchangeError",
    "WorkloadIdentityPrincipal",
    "decrypt_credential",
    "encrypt_credential",
    "exchange_workload_identity",
    "generate_kek_file",
    "get_key_wrapper",
    "get_pool_manager",
    "load_key_pools",
    "parse_key_pools_text",
    "reset_pool_manager",
    "reset_workload_cache",
]
