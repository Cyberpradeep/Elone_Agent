"""
Ed25519 signing of published canonical SOPs (Hub -> Execution Engine contract)
=============================================================================
Canonical JSON (must match the engine byte-for-byte):
    json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
canonical_hash = sha256(canonical bytes) as lowercase hex.
signature      = Ed25519 signature over the canonical bytes, lowercase hex (128 chars).

The private key is read from ELONE_HUB_ED25519_PRIVATE_KEY (32-byte seed, 64 hex chars) and the
key id from ELONE_HUB_ED25519_KEY_ID. They are read on every call (never cached), so a missing key
always fails closed. SOPs are signed once at publish time and never at read time.
"""

import datetime
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ENV_PRIVATE_KEY = "ELONE_HUB_ED25519_PRIVATE_KEY"
ENV_KEY_ID = "ELONE_HUB_ED25519_KEY_ID"
ALGORITHM = "Ed25519"
SIDECAR_SUFFIX = ".signature.json"

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


class SigningKeyUnavailable(RuntimeError):
    """The Hub signing key is missing or invalid (signing must fail closed)."""


@dataclass(frozen=True)
class SigningKey:
    key_id: str
    private_key: Ed25519PrivateKey
    public_key_hex: str


def canonical_json(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def canonical_hash(data: Any) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def _public_hex(public_key: Ed25519PublicKey) -> str:
    return public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()


def load_signing_key() -> SigningKey:
    """Loads the Hub signing key from the environment; raises SigningKeyUnavailable if absent/invalid."""
    raw_key = (os.getenv(ENV_PRIVATE_KEY) or "").strip()
    key_id = (os.getenv(ENV_KEY_ID) or "").strip()
    if not raw_key or not key_id:
        raise SigningKeyUnavailable(
            f"Hub Ed25519 signing key is not configured: set {ENV_PRIVATE_KEY} (64 hex chars) and {ENV_KEY_ID}. "
            "Generate one with: python -m auth.cli gen-signing-key"
        )
    if not _HEX64_RE.fullmatch(raw_key):
        raise SigningKeyUnavailable(f"{ENV_PRIVATE_KEY} must be exactly 64 hex characters (a 32-byte Ed25519 seed).")
    if not _KEY_ID_RE.fullmatch(key_id):
        raise SigningKeyUnavailable(f"{ENV_KEY_ID} must be 1-64 characters from [A-Za-z0-9._:-].")
    private_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw_key))
    return SigningKey(key_id=key_id, private_key=private_key, public_key_hex=_public_hex(private_key.public_key()))


def sign(data: Any, key: SigningKey) -> str:
    """Signs the canonical JSON bytes of `data`; returns the signature as lowercase hex."""
    return key.private_key.sign(canonical_json(data)).hex()


def verify(data: Any, signature_hex: str, public_key_hex: str) -> bool:
    """Verifies an Ed25519 signature over the canonical JSON bytes of `data`."""
    try:
        if not isinstance(signature_hex, str) or not _HEX128_RE.fullmatch(signature_hex):
            return False
        if not isinstance(public_key_hex, str) or not _HEX64_RE.fullmatch(public_key_hex):
            return False
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        public_key.verify(bytes.fromhex(signature_hex), canonical_json(data))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def generate_keypair() -> Tuple[str, str]:
    """Returns (private_key_hex, public_key_hex) for a new Ed25519 keypair (CLI use only)."""
    private_key = Ed25519PrivateKey.generate()
    seed = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return seed.hex(), _public_hex(private_key.public_key())


def semver_from_hub_version(version: Any) -> Optional[str]:
    """Hub canonical integer version N -> 'N.0.0' (None if not a non-negative integer)."""
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        return None
    return f"{version}.0.0"


def sidecar_path_for(canonical_path: str) -> str:
    base = canonical_path[: -len(".canonical.json")] if canonical_path.endswith(".canonical.json") else canonical_path
    return base + SIDECAR_SUFFIX


def build_signature_record(sop_id: str, version: str, data: Dict[str, Any], key: SigningKey) -> Dict[str, Any]:
    return {
        "sop_id": sop_id,
        "version": version,
        "canonical_sha256": canonical_hash(data),
        "ed25519_signature": sign(data, key),
        "key_id": key.key_id,
        "signed_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def sign_canonical_file(canonical_path: str, key: SigningKey) -> Dict[str, Any]:
    """Signs the canonical JSON exactly as stored on disk and writes the {sop_id}.signature.json sidecar."""
    with open(canonical_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Canonical SOP at '{canonical_path}' is not a JSON object.")
    stem = os.path.basename(canonical_path)[: -len(".canonical.json")]
    sop_id = str(data.get("sop_id") or stem)
    version = semver_from_hub_version(data.get("version"))
    if version is None:
        raise ValueError(f"Canonical SOP '{sop_id}' has no integer version; cannot sign.")
    record = build_signature_record(sop_id, version, data, key)
    out_path = sidecar_path_for(canonical_path)
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    os.replace(tmp_path, out_path)
    return record
