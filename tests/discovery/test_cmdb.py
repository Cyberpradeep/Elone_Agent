"""Tests for the CMDB used by tool discovery."""

import json

import pytest
from pydantic import ValidationError

from agents.a3_discovery.cmdb import CmdbRecord, InMemoryCmdb, synthetic_pilot_cmdb
from contracts.policy import EnvironmentEnum

TENANT = "tenant-01"


def _record(**overrides):
    data = dict(hostname="PRN-SRV-01", tenant_id=TENANT, environment="TEST", os="windows", ci_class="server",
                managed_by_engine=True)
    data.update(overrides)
    return CmdbRecord(**data)


def test_lookup_is_case_insensitive():
    cmdb = InMemoryCmdb([_record()])
    assert cmdb.lookup("prn-srv-01", TENANT).hostname == "prn-srv-01"
    assert cmdb.lookup("PRN-SRV-01", TENANT) is not None


def test_lookup_is_tenant_isolated():
    """Edge case 22: another tenant's host looks the same as an unknown host."""
    cmdb = InMemoryCmdb([_record(tenant_id="tenant-02")])
    assert cmdb.lookup("PRN-SRV-01", TENANT) is None
    assert cmdb.lookup("PRN-SRV-01", "tenant-02") is not None


def test_same_host_in_two_tenants_is_allowed_but_not_twice_in_one():
    InMemoryCmdb([_record(), _record(tenant_id="tenant-02")])
    with pytest.raises(ValueError, match="Duplicate"):
        InMemoryCmdb([_record(), _record(hostname="prn-srv-01")])


def test_records_cannot_carry_credentials():
    with pytest.raises(ValidationError):
        _record(password="Password123!")


@pytest.mark.parametrize("bad", ["host;rm", "host name", "-host"])
def test_bad_hostnames_rejected(bad):
    with pytest.raises(ValidationError):
        _record(hostname=bad)


def test_load_from_json_file(tmp_path):
    path = tmp_path / "cmdb.json"
    path.write_text(json.dumps([_record().model_dump(mode="json")]), encoding="utf-8")
    assert InMemoryCmdb.from_json_file(str(path)).lookup("prn-srv-01", TENANT) is not None


def test_json_file_with_secret_field_is_refused(tmp_path):
    item = {**_record().model_dump(mode="json"), "DV_PASS": "x"}
    path = tmp_path / "cmdb.json"
    path.write_text(json.dumps([item]), encoding="utf-8")
    with pytest.raises(ValidationError):
        InMemoryCmdb.from_json_file(str(path))


def test_json_file_must_be_a_list(tmp_path):
    path = tmp_path / "cmdb.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        InMemoryCmdb.from_json_file(str(path))


def test_synthetic_pilot_cmdb_covers_demo_hosts():
    cmdb = synthetic_pilot_cmdb(TENANT)
    assert cmdb.lookup("PROD-SQL-01", TENANT).environment == EnvironmentEnum.PROD
    assert cmdb.lookup("DC-01", TENANT).managed_by_engine is False
    assert len(cmdb.records_for(TENANT)) == 5
