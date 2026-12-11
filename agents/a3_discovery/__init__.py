"""Agent A3: Tool Discovery (B4).

Registry, connection and permission checks; CMDB target lookup; resource
locks with leases and fencing tokens.
"""

from agents.a3_discovery.cmdb import Cmdb, CmdbRecord, InMemoryCmdb, synthetic_pilot_cmdb
from agents.a3_discovery.discovery import ToolDiscovery, resource_key_for
from agents.a3_discovery.locks import (
    InMemoryLockManager,
    LockConflictError,
    LockError,
    ResourceLockManager,
    StaleLeaseError,
)

__all__ = [
    "Cmdb",
    "CmdbRecord",
    "InMemoryCmdb",
    "synthetic_pilot_cmdb",
    "ToolDiscovery",
    "resource_key_for",
    "InMemoryLockManager",
    "LockConflictError",
    "LockError",
    "ResourceLockManager",
    "StaleLeaseError",
]
