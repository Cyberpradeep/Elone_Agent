"""Pilot Tool Specifications (B2).

The v1 tool list from the work plan: Monitoring API (read), Windows services
and network via WinRM JEA, ServiceNow incidents, Backup API and PagerDuty.
Adding a tool beyond this list needs Latha's approval.

To add an operation: append an OperationSpec to that tool's `operations`.
To add a tool: define a ToolSpec below and include it in ALL_TOOL_SPECS.
Tool and operation names must match what the planner puts in ExecutionStep.
"""

from typing import Dict, List
from contracts.policy import RiskLevelEnum
from contracts.tools import OperationSpec, ToolContractError, ToolSpec

L1 = RiskLevelEnum.LEVEL_1_READONLY
L2 = RiskLevelEnum.LEVEL_2_LOW_MUTATION
L3 = RiskLevelEnum.LEVEL_3_HIGH_MUTATION


WINRM_JEA = ToolSpec(
    tool_name="winrm_jea",
    version="1.0.0",
    description="Windows services and network on test-lab endpoints via a WinRM JEA endpoint",
    default_timeout_seconds=30,
    operations=[
        OperationSpec(
            name="get_service",
            description="Read the status and start type of a Windows service",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["service.read"],
        ),
        OperationSpec(
            name="restart_service",
            description="Restart a Windows service",
            read_only=False,
            base_risk=L3,
            idempotent=False,
            required_scopes=["service.restart"],
            timeout_seconds=60,
        ),
        OperationSpec(
            name="nslookup",
            description="Resolve a DNS name from the target host",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["dns.read"],
        ),
        OperationSpec(
            name="flush_dns",
            description="Clear the DNS resolver cache on the target host",
            read_only=False,
            base_risk=L2,
            idempotent=True,
            required_scopes=["dns.flush"],
        ),
    ],
)


MONITORING = ToolSpec(
    tool_name="monitoring",
    version="1.0.0",
    description="Monitoring API, read-only health checks",
    default_timeout_seconds=15,
    operations=[
        OperationSpec(
            name="check_sql",
            description="Read SQL Server instance reachability and service status",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["monitoring.read"],
        ),
    ],
)


BACKUP_API = ToolSpec(
    tool_name="backup_api",
    version="1.0.0",
    description="Backup platform API for agent health and backup jobs",
    default_timeout_seconds=30,
    operations=[
        OperationSpec(
            name="agent_health",
            description="Read backup agent health and last successful backup time",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["backup.read"],
        ),
        OperationSpec(
            name="get_job_status",
            description="Read the status of a backup job",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["backup.read"],
        ),
        OperationSpec(
            name="run_backup",
            description="Start a backup job for a named policy",
            read_only=False,
            base_risk=L3,
            idempotent=False,
            required_scopes=["backup.run"],
            timeout_seconds=60,
        ),
    ],
)


SERVICENOW = ToolSpec(
    tool_name="servicenow",
    version="1.0.0",
    description="ServiceNow incident read and work notes",
    default_timeout_seconds=20,
    operations=[
        OperationSpec(
            name="get_incident",
            description="Read an incident record",
            read_only=True,
            base_risk=L1,
            idempotent=True,
            required_scopes=["incident.read"],
        ),
        OperationSpec(
            name="add_work_note",
            description="Append a work note to an incident",
            read_only=False,
            base_risk=L2,
            idempotent=False,
            required_scopes=["incident.write"],
        ),
    ],
)


PAGERDUTY = ToolSpec(
    tool_name="pagerduty",
    version="1.0.0",
    description="PagerDuty on-call paging for escalation",
    default_timeout_seconds=20,
    operations=[
        OperationSpec(
            name="trigger_page",
            description="Page the on-call engineer for a service, deduplicated by dedup key",
            read_only=False,
            base_risk=L2,
            idempotent=True,
            required_scopes=["page.trigger"],
        ),
    ],
)


ALL_TOOL_SPECS: List[ToolSpec] = [WINRM_JEA, MONITORING, BACKUP_API, SERVICENOW, PAGERDUTY]


def _index_by_name(specs: List[ToolSpec]) -> Dict[str, ToolSpec]:
    index: Dict[str, ToolSpec] = {}
    for spec in specs:
        if spec.tool_name in index:
            raise ToolContractError(f"DUPLICATE_TOOL: '{spec.tool_name}' is registered twice")
        index[spec.tool_name] = spec
    return index


TOOL_SPECS_BY_NAME: Dict[str, ToolSpec] = _index_by_name(ALL_TOOL_SPECS)


def get_tool_spec(tool_name: str) -> ToolSpec:
    """Return the registered ToolSpec, failing closed for unknown tools."""
    spec = TOOL_SPECS_BY_NAME.get(tool_name)
    if spec is None:
        raise ToolContractError(f"UNREGISTERED_TOOL: '{tool_name}' is not in the tool registry")
    return spec
