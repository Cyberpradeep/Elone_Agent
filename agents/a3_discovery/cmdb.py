"""CMDB Target Lookup (A3).

Every host a step targets must be a known configuration item (CI) in the
requesting tenant's CMDB, marked as managed by the engine. Lookups are
tenant-isolated: a host that exists only in another tenant's CMDB looks the
same as an unknown host, so nothing leaks across tenants.

CMDB records never hold credentials (extra fields are rejected).
"""

import json
import re
from abc import ABC, abstractmethod
from typing import Dict, Iterable, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from contracts.adapters import HOSTNAME_PATTERN
from contracts.policy import EnvironmentEnum


class CmdbRecord(BaseModel):
    """One configuration item the engine may target."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hostname: str = Field(..., max_length=253)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    environment: EnvironmentEnum
    os: Literal["windows", "linux"]
    ci_class: Literal["server", "workstation", "database", "domain_controller", "network"]
    managed_by_engine: bool = Field(..., description="False keeps the engine away even if the CI exists")
    owner_group: Optional[str] = Field(default=None, max_length=100)

    @field_validator("hostname")
    @classmethod
    def _hostname_is_valid(cls, value: str) -> str:
        if not re.match(HOSTNAME_PATTERN, value):
            raise ValueError(f"'{value}' is not a valid hostname")
        return value.lower()


class Cmdb(ABC):
    @abstractmethod
    def lookup(self, hostname: str, tenant_id: str) -> Optional[CmdbRecord]:
        """Return the tenant's record for hostname, or None."""


class InMemoryCmdb(Cmdb):
    """CMDB held in memory, loaded from records or a JSON file."""

    def __init__(self, records: Iterable[CmdbRecord]):
        self._records: Dict[Tuple[str, str], CmdbRecord] = {}
        for record in records:
            key = (record.tenant_id, record.hostname)
            if key in self._records:
                raise ValueError(f"Duplicate CMDB record for '{record.hostname}' in tenant '{record.tenant_id}'")
            self._records[key] = record

    @classmethod
    def from_json_file(cls, path: str) -> "InMemoryCmdb":
        """Load a JSON list of CmdbRecord objects. Unknown fields (e.g. passwords) are rejected."""
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, list):
            raise ValueError("CMDB file must contain a JSON list of records")
        return cls(CmdbRecord.model_validate(item) for item in raw)

    def lookup(self, hostname: str, tenant_id: str) -> Optional[CmdbRecord]:
        return self._records.get((tenant_id, (hostname or "").lower()))

    def records_for(self, tenant_id: str) -> List[CmdbRecord]:
        return [r for (tenant, _), r in self._records.items() if tenant == tenant_id]


def synthetic_pilot_cmdb(tenant_id: str) -> InMemoryCmdb:
    """Synthetic CIs for the five demo scenarios. Invented data only."""

    def ci(host: str, env: EnvironmentEnum, ci_class: str, managed: bool = True) -> CmdbRecord:
        return CmdbRecord(hostname=host, tenant_id=tenant_id, environment=env, os="windows", ci_class=ci_class,
                          managed_by_engine=managed, owner_group="Synthetic Ops")

    return InMemoryCmdb([
        ci("PRN-SRV-01", EnvironmentEnum.TEST, "server"),  # INC-2041
        ci("WKS-0142", EnvironmentEnum.TEST, "workstation"),  # INC-2042
        ci("PROD-SQL-01", EnvironmentEnum.PROD, "database"),  # INC-2043: production raises risk
        ci("BKP-SRV-01", EnvironmentEnum.TEST, "server"),  # INC-2045
        ci("DC-01", EnvironmentEnum.PROD, "domain_controller", managed=False),  # Never touched by the engine
    ])


def load_asset_csv_cmdb_records(
    tenant_id: str,
    csv_path: Optional[str] = None,
) -> List[CmdbRecord]:
    """Load valid host CIs from device_assests/Asset Management - Sheet1.csv."""
    from shared.asset_lookup import list_all_assets

    records: List[CmdbRecord] = []
    seen: set[str] = set()
    for asset in list_all_assets(csv_path):
        host = (asset.get("hostname") or "").strip()
        if not host or not re.match(HOSTNAME_PATTERN, host):
            continue
        low = host.lower()
        if low in seen:
            continue
        seen.add(low)
        os_norm: Literal["windows", "linux"] = "linux" if asset.get("target_os") == "linux" else "windows"
        records.append(
            CmdbRecord(
                hostname=host,
                tenant_id=tenant_id,
                environment=EnvironmentEnum.DEV,
                os=os_norm,
                ci_class="workstation",
                managed_by_engine=True,
                owner_group="Asset CSV Inventory",
            )
        )
    return records


def pilot_and_asset_cmdb(
    tenant_id: str,
    csv_path: Optional[str] = None,
) -> InMemoryCmdb:
    """Combine synthetic pilot CIs with valid devices from Asset Management CSV."""
    base_records = synthetic_pilot_cmdb(tenant_id).records_for(tenant_id)
    known_hosts = {r.hostname.lower() for r in base_records}
    extra = [r for r in load_asset_csv_cmdb_records(tenant_id, csv_path) if r.hostname.lower() not in known_hosts]
    return InMemoryCmdb([*base_records, *extra])
