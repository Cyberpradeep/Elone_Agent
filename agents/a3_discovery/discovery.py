"""Tool Discovery Agent (A3).

Before a plan runs, discovery checks every step against three sources:

1. Tool registry: is the tool installed, reachable and authorised for this
   operation? (edge cases 5, 6, 7)
2. CMDB: is the step's target host a known, in-scope item of this tenant?
   (edge case 38) Its environment tells the policy engine whether production
   risk elevation applies.
3. Resource locks: which resource each state-changing step would lock, so
   two runs never change the same resource at once (edge case 20).

Discovery never stops diagnostics: read-only steps that pass stay runnable
even when a state-changing step is blocked (INC-2043).
"""

from typing import Any, Dict, List, Optional, Tuple

from contracts.discovery import (
    DiscoveryReport,
    ResourceLease,
    StepDiscovery,
    TargetStatusEnum,
    TARGET_OK,
)
from contracts.plan import HUMAN_HANDOVER_OPERATION, HUMAN_HANDOVER_TOOL, ExecutionPlan, ExecutionStep
from agents.a3_discovery.cmdb import Cmdb
from agents.a3_discovery.locks import DEFAULT_TTL_SECONDS, ResourceLockManager
from tools.registry.registry import ToolAccessStatusEnum, ToolRegistry

# Which parameter holds the host a step acts on. Tools not listed act on SaaS systems with no CMDB target.
TARGET_PARAMETERS: Dict[Tuple[str, Optional[str]], str] = {
    ("winrm_jea", None): "target_host",  # Every winrm_jea operation
    ("shell_exec", None): "target_host",  # Optional target_host when acting on a managed host
    ("monitoring", "check_sql"): "instance",
    ("backup_api", "agent_health"): "agent_host",
}

# Operating systems each host-based tool can act on
TOOL_TARGET_OS: Dict[str, str] = {"winrm_jea": "windows", "monitoring": "windows", "shell_exec": "windows"}

# State-changing operations that need no lock: append-only or deduplicated by the target system
NO_LOCK_OPERATIONS = {
    ("servicenow", "add_work_note"),
    ("pagerduty", "trigger_page"),
    ("email", "send_email"),
    ("solandra", "resolve_ticket"),
    (HUMAN_HANDOVER_TOOL, HUMAN_HANDOVER_OPERATION),  # Manual step: nothing to lock
}


def _target_parameter(tool: str, operation: str) -> Optional[str]:
    return TARGET_PARAMETERS.get((tool, operation)) or TARGET_PARAMETERS.get((tool, None))


def _is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("${")


def _host_of(value: str) -> str:
    """SQL instances look like HOST\\INSTANCE; the CMDB knows the host."""
    return value.split("\\", 1)[0]


def resource_key_for(tenant_id: str, step: ExecutionStep, host: Optional[str]) -> Optional[str]:
    """Lock key for a state-changing step, or None if it needs no lock.

    Unknown state-changing operations lock the whole host (or tool) to fail safe.
    """
    tool, op, params = step.tool_name, step.operation, step.parameters
    if (tool, op) in NO_LOCK_OPERATIONS:
        return None
    if tool == "winrm_jea" and op in {"restart_service", "stop_service", "start_service"} and host:
        return f"{tenant_id}/host/{host.lower()}/service/{str(params.get('name', '')).lower()}"
    if tool == "winrm_jea" and op == "flush_dns" and host:
        return f"{tenant_id}/host/{host.lower()}/dns-cache"
    if tool == "backup_api" and op == "run_backup":
        return f"{tenant_id}/backup-policy/{str(params.get('policy', '')).lower()}"
    if host:
        return f"{tenant_id}/host/{host.lower()}"
    return f"{tenant_id}/tool/{tool}"


class ToolDiscovery:
    """Checks tools, targets and lockable resources for a plan."""

    def __init__(self, registry: ToolRegistry, cmdb: Cmdb, locks: ResourceLockManager):
        self.registry = registry
        self.cmdb = cmdb
        self.locks = locks

    def _is_read_only(self, step: ExecutionStep) -> bool:
        try:
            op = self.registry.get_spec(step.tool_name).get_operation(step.operation)
        except ValueError:
            return False  # Unknown tool: treat as state-changing (fail safe)
        return bool(op and op.read_only)

    def _resolve_target(self, step: ExecutionStep, tenant_id: str):
        param = _target_parameter(step.tool_name, step.operation)
        if param is None:
            return None, TargetStatusEnum.NOT_APPLICABLE, None
        value = step.parameters.get(param)
        if value is None:
            # Optional target (e.g. backup agent_health without agent_host) acts on the platform itself
            return None, TargetStatusEnum.NOT_APPLICABLE, None
        if _is_placeholder(value):
            return str(value), TargetStatusEnum.UNRESOLVED, None

        host = _host_of(str(value))
        record = self.cmdb.lookup(host, tenant_id)
        if record is None:
            return host, TargetStatusEnum.NOT_IN_INVENTORY, None
        host = record.hostname  # Canonical CMDB name
        if not record.managed_by_engine:
            return host, TargetStatusEnum.OUT_OF_SCOPE, record.environment
        expected_os = TOOL_TARGET_OS.get(step.tool_name)
        if expected_os and record.os != expected_os:
            return host, TargetStatusEnum.OS_MISMATCH, record.environment
        return host, TargetStatusEnum.RESOLVED, record.environment

    def discover_step(self, step: ExecutionStep, tenant_id: str) -> StepDiscovery:
        access = self.registry.check_access(step.tool_name, step.operation)
        read_only = self._is_read_only(step)
        target, target_status, environment = self._resolve_target(step, tenant_id)

        reasons: List[str] = []
        if access.status != ToolAccessStatusEnum.AVAILABLE:
            reasons.append(access.status.value)
        if target_status not in TARGET_OK:
            reasons.append(f"TARGET_{target_status.value}")

        lock_host = target if target_status == TargetStatusEnum.RESOLVED else None
        resource_key = None if read_only else resource_key_for(tenant_id, step, lock_host)

        return StepDiscovery(
            step_number=step.step_number,
            tool_name=step.tool_name,
            operation=step.operation,
            read_only=read_only,
            tool_status=access.status.value,
            missing_scopes=list(access.missing_scopes),
            target=target,
            target_status=target_status,
            target_environment=environment,
            resource_key=resource_key,
            blocked_reasons=reasons,
        )

    def discover(self, plan: ExecutionPlan, tenant_id: str) -> DiscoveryReport:
        """Check every step of a plan. Never raises for a blocked step; the report says why."""
        return DiscoveryReport(
            issue_id=plan.issue_id,
            tenant_id=tenant_id,
            plan_hash=plan.plan_hash,
            steps=[self.discover_step(step, tenant_id) for step in plan.steps],
        )

    def acquire_locks(self, report: DiscoveryReport, run_id: str,
                      ttl_seconds: int = DEFAULT_TTL_SECONDS) -> List[ResourceLease]:
        """Lock every resource the ready state-changing steps will change, all or nothing.

        Raises LockConflictError if another run holds any of them.
        """
        keys = [step.resource_key for step in report.steps if step.resource_key and step.ready]
        return self.locks.acquire_all(keys, owner=run_id, ttl_seconds=ttl_seconds)
