"""Dev-only host credentials from a local JSON file outside the repository.

Credentials normally come from the vault through the CredentialBroker. For local
development only, ELONE_DEV_CREDENTIALS_FILE may point at a JSON file such as:

    {"hosts": {"WKS-101": {"username": "svc_ops1", "password": "..."}}}

The file must live outside the repository so it can never be committed, and it is
refused outside ELONE_ENV=dev. Values are returned as SecretStr and never logged.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional, Tuple

from pydantic import SecretStr

from shared.environment import require_dev

logger = logging.getLogger(__name__)

ENV_DEV_CREDENTIALS_FILE = "ELONE_DEV_CREDENTIALS_FILE"
_REPO_ROOT = Path(__file__).resolve().parents[2]


class DevCredentialsError(RuntimeError):
    """The dev credentials file is misplaced, unreadable or malformed. Messages hold no secrets."""


def dev_credentials_for_host(hostname: str) -> Optional[Tuple[str, SecretStr]]:
    """(username, password) for hostname from the dev file, or None if no file is configured.

    Raises DevOnlyFeatureError outside dev and DevCredentialsError for a bad file.
    """
    raw_path = os.environ.get(ENV_DEV_CREDENTIALS_FILE, "").strip()
    if not raw_path:
        return None
    require_dev("Local credentials file (ELONE_DEV_CREDENTIALS_FILE)")

    path = Path(raw_path).resolve()
    if path == _REPO_ROOT or _REPO_ROOT in path.parents:
        raise DevCredentialsError(f"{ENV_DEV_CREDENTIALS_FILE} must point outside the repository")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("Dev credentials file could not be read: %s", type(exc).__name__)
        raise DevCredentialsError(f"{ENV_DEV_CREDENTIALS_FILE} could not be read as JSON") from exc

    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, dict):
        raise DevCredentialsError(f"{ENV_DEV_CREDENTIALS_FILE} must hold a 'hosts' object")
    wanted = (hostname or "").strip().lower()
    for name, entry in hosts.items():
        if str(name).strip().lower() != wanted:
            continue
        if not isinstance(entry, dict) or not entry.get("username") or not entry.get("password"):
            raise DevCredentialsError(f"Dev credentials entry for a host is missing username or password")
        return str(entry["username"]), SecretStr(str(entry["password"]))
    return None
