"""The four engine caches."""

import pytest

from cache import EngineCaches, PlanCache
from contracts.plan import ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPStatusEnum
from hub_client.mock_hub import MockHubService
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def caches(clock):
    return EngineCaches(clock=clock)


@pytest.fixture
def sop():
    return MockHubService().get_sop_version("SOP-WIN-014", "1.0.0")


# --- knowledge cache ---


def test_sop_served_when_hub_reports_same_hash(caches, sop):
    assert caches.knowledge.put_sop(sop)
    hit = caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256)
    assert hit == sop


def test_stale_sop_is_never_served(caches, sop):
    """Edge case 21: the Hub now reports a different hash (SOP changed or replaced)."""
    caches.knowledge.put_sop(sop)
    assert caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash="f" * 64) is None
    # And the stale entry is gone, even for a caller with the old hash
    assert caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256) is None


def test_current_hash_is_mandatory(caches, sop):
    caches.knowledge.put_sop(sop)
    with pytest.raises(TypeError):
        caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0")


def test_only_published_and_intact_sops_are_cached(caches, sop):
    assert not caches.knowledge.put_sop(sop.model_copy(update={"status": SOPStatusEnum.DEACTIVATED}))
    tampered = sop.model_copy(update={"body_json": {**sop.body_json, "title": "changed"}})
    assert not caches.knowledge.put_sop(tampered)


def test_sop_cache_is_tenant_isolated(caches, sop):
    caches.knowledge.put_sop(sop)
    assert caches.knowledge.get_sop("tenant-other", "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256) is None


def test_sop_expires(caches, sop, clock):
    caches.knowledge.put_sop(sop)
    clock.now += 301
    assert caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256) is None


def test_catalog_keeps_only_own_tenant(caches, sop):
    other = sop.sop.model_copy(update={"tenant_id": "tenant-other", "sop_id": "SOP-NET-006"})
    caches.knowledge.put_catalog(TENANT, [sop.sop, other])
    assert [r.sop_id for r in caches.knowledge.get_catalog(TENANT)] == ["SOP-WIN-014"]


# --- plan cache ---


def _steps():
    return [ExecutionStep(step_number=1, title="Restart spooler", tool_name="winrm_jea", operation="restart_service",
                          parameters={"name": "Spooler", "target_host": "PRN-SRV-01"},
                          risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION)]


def test_plan_hit_builds_fresh_plan_for_new_issue(caches, sop):
    fp = PlanCache.inputs_fingerprint({"hostname": "PRN-SRV-01"})
    caches.plans.put(sop.sop, fp, _steps())
    plan = caches.plans.get_plan("INC-2050", sop.sop, fp)
    assert plan.issue_id == "INC-2050" and plan.steps == _steps()
    from contracts.plan import ExecutionPlan
    assert plan.plan_hash == ExecutionPlan.create(issue_id="INC-2050", sop=sop.sop, steps=_steps()).plan_hash


def test_plan_miss_for_other_inputs_or_sop_version(caches, sop):
    fp = PlanCache.inputs_fingerprint({"hostname": "PRN-SRV-01"})
    caches.plans.put(sop.sop, fp, _steps())
    assert caches.plans.get_plan("INC-2050", sop.sop, PlanCache.inputs_fingerprint({"hostname": "OTHER"})) is None
    new_version = sop.sop.model_copy(update={"canonical_hash": "e" * 64})
    assert caches.plans.get_plan("INC-2050", new_version, fp) is None


# --- resource state and tool response caches ---


def test_resource_state_put_get_and_host_invalidation(caches):
    caches.states.put(TENANT, "PRN-SRV-01", "service/Spooler", {"status": "RUNNING"})
    assert caches.states.get(TENANT, "prn-srv-01", "service/spooler") == {"status": "RUNNING"}
    assert caches.states.invalidate_host(TENANT, "PRN-SRV-01") == 1
    assert caches.states.get(TENANT, "prn-srv-01", "service/spooler") is None


def test_resource_state_is_short_lived(caches, clock):
    caches.states.put(TENANT, "PRN-SRV-01", "service/Spooler", {"status": "RUNNING"})
    clock.now += 31
    assert caches.states.get(TENANT, "PRN-SRV-01", "service/Spooler") is None


def test_only_successful_read_only_replies_are_cached(caches):
    registry, adapters = build_mock_registry()
    read_params = {"name": "Spooler", "target_host": "PRN-SRV-01"}
    read = registry.invoke("winrm_jea", "get_service", read_params)
    change = registry.invoke("winrm_jea", "restart_service", read_params)
    failed = registry.invoke("winrm_jea", "get_service", {"name": "NoSuchSvc", "target_host": "PRN-SRV-01"})
    assert caches.tools.put(TENANT, read_params, read)
    assert not caches.tools.put(TENANT, read_params, change)
    assert not caches.tools.put(TENANT, {"name": "NoSuchSvc", "target_host": "PRN-SRV-01"}, failed)
    assert caches.tools.get(TENANT, "winrm_jea", "get_service", read_params) == read
    assert caches.tools.get(TENANT, "winrm_jea", "restart_service", read_params) is None


def test_tool_cache_expires_fast(caches, clock):
    registry, _ = build_mock_registry()
    params = {"instance": "PROD-SQL-01"}
    caches.tools.put(TENANT, params, registry.invoke("monitoring", "check_sql", params))
    clock.now += 16
    assert caches.tools.get(TENANT, "monitoring", "check_sql", params) is None


def test_engine_cache_stats(caches, sop):
    caches.knowledge.put_sop(sop)
    caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256)
    stats = {s.name: s for s in caches.stats()}
    assert stats["knowledge"].hits == 1 and set(stats) == {"knowledge", "plan", "resource_state", "tool_response"}
