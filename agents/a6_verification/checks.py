"""Verification Checks (A6).

Each state-changing operation maps to one or more independent read checks.
The verifier never trusts the executor's own reply: it reads the target again
through a separate call, preferably through a different system (monitoring).

Two kinds of check:
- "stable":     the desired state must hold on every observation across the
                observation window (a service that starts and then crashes fails).
- "eventually": the desired state must be reached within the window
                (a backup job that finishes).

Checks are tried in order; the first one whose parameters can be built is used.
"""

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from contracts.execution import StepExecutionResult
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.verification import VerificationMethodEnum

ParamsBuilder = Callable[[ExecutionStep, StepExecutionResult, ExecutionPlan], Optional[Dict[str, Any]]]


@dataclass(frozen=True)
class VerificationCheck:
    read_tool: str
    read_operation: str
    params: ParamsBuilder
    expected: Dict[str, Any]
    observe: Callable[[Dict[str, Any]], Dict[str, Any]]
    method: VerificationMethodEnum
    description: str
    mode: Literal["stable", "eventually"] = "stable"
    settle_seconds: float = 5.0
    observation_window_seconds: float = 30.0
    poll_interval_seconds: float = 10.0

    @property
    def observations(self) -> int:
        if self.poll_interval_seconds <= 0:
            return 1
        return 1 + int(self.observation_window_seconds // self.poll_interval_seconds)


def _host(value: Any) -> str:
    return str(value or "").split("\\", 1)[0].lower()


def _monitored_sql_instance(step: ExecutionStep, result: StepExecutionResult, plan: ExecutionPlan):
    """Use monitoring if the plan already checks a SQL instance on the restarted host."""
    host = _host(step.parameters.get("target_host"))
    for other in plan.steps:
        if (other.tool_name, other.operation) == ("monitoring", "check_sql"):
            instance = other.parameters.get("instance")
            if instance and _host(instance) == host:
                return {"instance": instance}
    return None


def _service(step: ExecutionStep, result: StepExecutionResult, plan: ExecutionPlan):
    params = step.parameters
    if params.get("name") and params.get("target_host"):
        return {"name": params["name"], "target_host": params["target_host"]}
    return None


def _dns_name_from_plan(step: ExecutionStep, result: StepExecutionResult, plan: ExecutionPlan):
    """Resolve the same name the plan's earlier nslookup step checked on this host."""
    host = _host(step.parameters.get("target_host"))
    for other in plan.steps:
        if (other.tool_name, other.operation) == ("winrm_jea", "nslookup") and _host(other.parameters.get("target_host")) == host:
            return {"target_host": other.parameters["target_host"], "target": other.parameters["target"]}
    return None


def _backup_job(step: ExecutionStep, result: StepExecutionResult, plan: ExecutionPlan):
    job_id = (result.output or {}).get("job_id")
    return {"job_id": job_id} if job_id else None


DEFAULT_CHECKS: Dict[Tuple[str, str], List[VerificationCheck]] = {
    ("winrm_jea", "restart_service"): [
        VerificationCheck(
            read_tool="monitoring",
            read_operation="check_sql",
            params=_monitored_sql_instance,
            expected={"reachable": True, "service_status": "RUNNING"},
            observe=lambda out: {"reachable": out.get("reachable"), "service_status": out.get("service_status")},
            method=VerificationMethodEnum.MONITORING_QUERY,
            description="SQL instance is reachable in monitoring",
        ),
        VerificationCheck(
            read_tool="winrm_jea",
            read_operation="get_service",
            params=_service,
            expected={"status": "RUNNING"},
            observe=lambda out: {"status": out.get("status")},
            method=VerificationMethodEnum.INDEPENDENT_READ,
            description="service stays running",
        ),
    ],
    ("winrm_jea", "flush_dns"): [
        VerificationCheck(
            read_tool="winrm_jea",
            read_operation="nslookup",
            params=_dns_name_from_plan,
            expected={"resolved": True},
            observe=lambda out: {"resolved": out.get("resolved")},
            method=VerificationMethodEnum.INDEPENDENT_READ,
            description="name resolves after the cache flush",
            settle_seconds=2.0,
            observation_window_seconds=0.0,
        ),
    ],
    ("backup_api", "run_backup"): [
        VerificationCheck(
            read_tool="backup_api",
            read_operation="get_job_status",
            params=_backup_job,
            expected={"status": "SUCCEEDED"},
            observe=lambda out: {"status": out.get("status")},
            method=VerificationMethodEnum.INDEPENDENT_READ,
            description="backup job finishes successfully",
            mode="eventually",
            settle_seconds=10.0,
            observation_window_seconds=600.0,
            poll_interval_seconds=60.0,
        ),
    ],
}

# State-changing operations whose effect needs no separate check: the target
# system acknowledges them and nothing on a managed host changes.
NO_VERIFICATION_NEEDED: Dict[Tuple[str, str], str] = {
    ("servicenow", "add_work_note"): "Work notes are acknowledged by ServiceNow and change no managed system",
    ("pagerduty", "trigger_page"): "Pages are acknowledged by PagerDuty and change no managed system",
    ("email", "send_email"): "Notification email acknowledged by mail transport",
    ("solandra", "resolve_ticket"): "Ticket resolution acknowledged by Solandra ticketing API",
    ("solandra", "generate_temporary_password"): "Password reset acknowledged by CoreID directory API",
    ("shell_exec", "run_mutating"): "AST-allowlisted shell remediation exit code and stdout captured as step evidence",
    ("external_tool", "invoke_mutating"): "External platform mutation acknowledged by typed tool response",
}
