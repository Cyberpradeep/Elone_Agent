"""The Four Engine Caches (B9).

KnowledgeCache     Verified SOP bodies and the published catalog from the Hub.
                   Saves the download, never the status check: get_sop() needs
                   the SOP's current hash from a live Hub status call, so a
                   stale SOP is never served (edge case 21) and a Hub outage
                   still stops new runs (security rule 7).
PlanCache          Built plan steps for one SOP version and one set of inputs.
                   The key includes the SOP's canonical hash, so a new SOP
                   version can never reuse an old plan.
ResourceStateCache Short-lived observed state of a resource (service status,
                   SQL health) for diagnostics and discovery. Dropped for a host
                   as soon as anything changes on it.
ToolResponseCache  Short-lived successful replies of read-only tool calls, so
                   repeated reads (parallel diagnostics, alert storms) do not
                   hit the target again. State-changing calls are never cached.

None of these caches is used by the executor's state checks or by the
verifier: those always read the target live.
"""

from typing import Any, Dict, List, Optional, Tuple

from contracts.canonical import compute_canonical_hash
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.sop import SOPReference, SOPStatusEnum, SignedSOPPayload
from contracts.execution import InvocationOutcomeEnum
from cache.core import TtlCache
from tools.adapters.base import AdapterResult
from tools.registry.specs import TOOL_SPECS_BY_NAME


def sop_tag(sop_id: str) -> str:
    return f"sop:{sop_id}"


def host_tag(host: str) -> str:
    return f"host:{host.lower()}"


def host_from_params(params: Dict[str, Any]) -> Optional[str]:
    """The host an operation acts on, from its parameters."""
    for key in ("target_host", "agent_host"):
        if params.get(key):
            return str(params[key]).lower()
    if params.get("instance"):
        return str(params["instance"]).split("\\", 1)[0].lower()
    return None


def is_read_only(tool: str, operation: str) -> bool:
    spec = TOOL_SPECS_BY_NAME.get(tool)
    op = spec.get_operation(operation) if spec else None
    return bool(op and op.read_only)


class KnowledgeCache:
    def __init__(self, ttl_seconds: float = 300, max_entries: int = 1000, clock=None):
        kwargs = {"clock": clock} if clock else {}
        self.cache = TtlCache("knowledge", ttl_seconds, max_entries, **kwargs)

    def put_sop(self, payload: SignedSOPPayload) -> bool:
        """Cache a SOP that the Hub client has already verified. Only PUBLISHED SOPs are cached."""
        if payload.status != SOPStatusEnum.PUBLISHED:
            return False
        if compute_canonical_hash(payload.body_json) != payload.canonical_sha256:
            return False
        sop = payload.sop
        self.cache.set(sop.tenant_id, ("sop", sop.sop_id, sop.version), payload, tags=[sop_tag(sop.sop_id)])
        return True

    def get_sop(self, tenant_id: str, sop_id: str, version: str, *, current_hash: str) -> Optional[SignedSOPPayload]:
        """Cached SOP, only if it still matches the hash the Hub reports right now."""
        payload: Optional[SignedSOPPayload] = self.cache.get(tenant_id, ("sop", sop_id, version))
        if payload is None:
            return None
        intact = compute_canonical_hash(payload.body_json) == payload.canonical_sha256
        if not intact or payload.canonical_sha256 != current_hash or payload.sop.tenant_id != tenant_id:
            self.cache.invalidate(tenant_id, ("sop", sop_id, version))
            return None
        return payload

    def put_catalog(self, tenant_id: str, refs: List[SOPReference]) -> None:
        own = [r for r in refs if r.tenant_id == tenant_id]
        self.cache.set(tenant_id, ("catalog",), own, tags=["catalog"] + [sop_tag(r.sop_id) for r in own])

    def get_catalog(self, tenant_id: str) -> Optional[List[SOPReference]]:
        return self.cache.get(tenant_id, ("catalog",))

    def invalidate_sop(self, tenant_id: str, sop_id: str) -> int:
        return self.cache.invalidate_tag(tenant_id, sop_tag(sop_id))


class PlanCache:
    def __init__(self, ttl_seconds: float = 3600, max_entries: int = 1000, clock=None):
        kwargs = {"clock": clock} if clock else {}
        self.cache = TtlCache("plan", ttl_seconds, max_entries, **kwargs)

    @staticmethod
    def inputs_fingerprint(inputs: Dict[str, Any]) -> str:
        """Hash of everything the plan's parameters were resolved from (ticket entities, CMDB data)."""
        return compute_canonical_hash(inputs)

    @staticmethod
    def _key(sop: SOPReference, fingerprint: str) -> Tuple[str, str, str, str]:
        return ("plan", sop.sop_id, sop.version, f"{sop.canonical_hash}:{fingerprint}")

    def put(self, sop: SOPReference, inputs_fingerprint: str, steps: List[ExecutionStep]) -> None:
        self.cache.set(sop.tenant_id, self._key(sop, inputs_fingerprint), list(steps), tags=[sop_tag(sop.sop_id)])

    def get_plan(self, issue_id: str, sop: SOPReference, inputs_fingerprint: str) -> Optional[ExecutionPlan]:
        """A fresh plan for this issue from cached steps. The plan hash is recomputed, never cached."""
        steps = self.cache.get(sop.tenant_id, self._key(sop, inputs_fingerprint))
        if steps is None:
            return None
        return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=steps)

    def invalidate_sop(self, tenant_id: str, sop_id: str) -> int:
        return self.cache.invalidate_tag(tenant_id, sop_tag(sop_id))


class ResourceStateCache:
    def __init__(self, ttl_seconds: float = 30, max_entries: int = 5000, clock=None):
        kwargs = {"clock": clock} if clock else {}
        self.cache = TtlCache("resource_state", ttl_seconds, max_entries, **kwargs)

    def put(self, tenant_id: str, host: str, resource: str, state: Dict[str, Any],
            ttl_seconds: Optional[float] = None) -> None:
        self.cache.set(tenant_id, ("state", host.lower(), resource.lower()), state, ttl_seconds,
                       tags=[host_tag(host)])

    def get(self, tenant_id: str, host: str, resource: str) -> Optional[Dict[str, Any]]:
        return self.cache.get(tenant_id, ("state", host.lower(), resource.lower()))

    def invalidate_host(self, tenant_id: str, host: str) -> int:
        return self.cache.invalidate_tag(tenant_id, host_tag(host))


class ToolResponseCache:
    def __init__(self, ttl_seconds: float = 15, max_entries: int = 5000, clock=None):
        kwargs = {"clock": clock} if clock else {}
        self.cache = TtlCache("tool_response", ttl_seconds, max_entries, **kwargs)

    @staticmethod
    def _key(tool: str, operation: str, params: Dict[str, Any]) -> Tuple[str, str]:
        return ("tool", compute_canonical_hash({"tool": tool, "op": operation, "params": params}))

    def put(self, tenant_id: str, params: Dict[str, Any], result: AdapterResult) -> bool:
        """Cache a reply only if the call succeeded and the operation is read-only."""
        if result.outcome != InvocationOutcomeEnum.SUCCESS or not is_read_only(result.tool_name, result.operation):
            return False
        host = host_from_params(params)
        self.cache.set(tenant_id, self._key(result.tool_name, result.operation, params), result,
                       tags=[host_tag(host)] if host else [])
        return True

    def get(self, tenant_id: str, tool: str, operation: str, params: Dict[str, Any]) -> Optional[AdapterResult]:
        if not is_read_only(tool, operation):
            return None
        return self.cache.get(tenant_id, self._key(tool, operation, params))

    def invalidate_host(self, tenant_id: str, host: str) -> int:
        return self.cache.invalidate_tag(tenant_id, host_tag(host))
