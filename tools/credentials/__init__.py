"""Secrets vault access and per-step short-lived credentials (B3)."""

from tools.credentials.broker import (
    CredentialBinding,
    CredentialBroker,
    CredentialError,
    CredentialKindEnum,
    StepCredential,
)
from tools.credentials.vault import (
    HashiCorpVaultSource,
    InMemorySecretSource,
    SecretRecord,
    SecretSource,
    SecretSourceError,
)

__all__ = [
    "CredentialBinding",
    "CredentialBroker",
    "CredentialError",
    "CredentialKindEnum",
    "StepCredential",
    "HashiCorpVaultSource",
    "InMemorySecretSource",
    "SecretRecord",
    "SecretSource",
    "SecretSourceError",
]
