"""Typed Adapter Input/Output Schemas.

Every tool operation takes a typed input model and returns a typed output model.
Adapters never accept free-form command strings. Field patterns reject shell
metacharacters, so a value such as "Spooler; Stop-Computer" fails validation
before any adapter runs (team rule 5: check the whole command and its arguments).

Mock adapters (B2) and real adapters (B3) must accept and return exactly these
models, so the executor cannot tell them apart. Parameters that refer to a
previous step's output (e.g. "${steps.x}") must be resolved before validation;
an unresolved placeholder fails the patterns on purpose.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Type
from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress
from typing_extensions import Annotated
from contracts.tools import ToolContractError

HOSTNAME_PATTERN = (
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
SERVICE_NAME_PATTERN = r"^[A-Za-z0-9_.-]{1,80}$"
SQL_INSTANCE_PATTERN = r"^[A-Za-z0-9_.-]{1,64}(?:\\[A-Za-z0-9_$-]{1,16})?$"
SAFE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
INCIDENT_NUMBER_PATTERN = r"^[A-Z]{2,5}-?\d{4,10}$"
PAGERDUTY_SERVICE_PATTERN = r"^[A-Z0-9]{5,10}$"
DEDUP_KEY_PATTERN = r"^[A-Za-z0-9_.:-]{1,255}$"

HostName = Annotated[str, Field(pattern=HOSTNAME_PATTERN, max_length=253)]
ServiceName = Annotated[str, Field(pattern=SERVICE_NAME_PATTERN)]
SafeId = Annotated[str, Field(pattern=SAFE_ID_PATTERN)]
IncidentNumber = Annotated[str, Field(pattern=INCIDENT_NUMBER_PATTERN)]


class AdapterInput(BaseModel):
    """Base class for every adapter input. Immutable; unknown fields rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class AdapterOutput(BaseModel):
    """Base class for every adapter output. Immutable; unknown fields rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ServiceStatusEnum(str, Enum):
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    START_PENDING = "START_PENDING"
    STOP_PENDING = "STOP_PENDING"
    PAUSED = "PAUSED"
    UNKNOWN = "UNKNOWN"


class ServiceStartTypeEnum(str, Enum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL = "MANUAL"
    DISABLED = "DISABLED"


class BackupJobStatusEnum(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class PageSeverityEnum(str, Enum):
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


# --- winrm_jea ---


class GetServiceInput(AdapterInput):
    target_host: HostName
    name: ServiceName


class GetServiceOutput(AdapterOutput):
    name: ServiceName
    status: ServiceStatusEnum
    start_type: Optional[ServiceStartTypeEnum] = None


class RestartServiceInput(AdapterInput):
    target_host: HostName
    name: ServiceName


class RestartServiceOutput(AdapterOutput):
    name: ServiceName
    previous_status: ServiceStatusEnum
    status: ServiceStatusEnum


class NslookupInput(AdapterInput):
    target_host: HostName = Field(..., description="Host the lookup runs on")
    target: HostName = Field(..., description="DNS name to resolve")


class NslookupOutput(AdapterOutput):
    target: HostName
    resolved: bool
    addresses: List[IPvAnyAddress] = Field(default_factory=list)
    dns_server: Optional[IPvAnyAddress] = None


class FlushDnsInput(AdapterInput):
    target_host: HostName


class FlushDnsOutput(AdapterOutput):
    flushed: bool


# --- monitoring ---


class CheckSqlInput(AdapterInput):
    instance: str = Field(..., pattern=SQL_INSTANCE_PATTERN)


class CheckSqlOutput(AdapterOutput):
    instance: str = Field(..., pattern=SQL_INSTANCE_PATTERN)
    reachable: bool
    service_status: ServiceStatusEnum
    last_error: Optional[str] = Field(default=None, max_length=2000)


# --- backup_api ---


class AgentHealthInput(AdapterInput):
    agent_host: Optional[HostName] = None


class AgentHealthOutput(AdapterOutput):
    healthy: bool
    agent_version: Optional[str] = Field(default=None, max_length=64)
    last_success_at: Optional[datetime] = None


class GetJobStatusInput(AdapterInput):
    job_id: SafeId


class GetJobStatusOutput(AdapterOutput):
    job_id: SafeId
    status: BackupJobStatusEnum
    finished_at: Optional[datetime] = None
    error: Optional[str] = Field(default=None, max_length=2000)


class RunBackupInput(AdapterInput):
    policy: SafeId


class RunBackupOutput(AdapterOutput):
    job_id: SafeId
    status: BackupJobStatusEnum


# --- servicenow ---


class GetIncidentInput(AdapterInput):
    incident_number: IncidentNumber


class GetIncidentOutput(AdapterOutput):
    incident_number: IncidentNumber
    state: str = Field(..., min_length=1, max_length=40)
    short_description: str = Field(..., max_length=160)
    assignment_group: Optional[str] = Field(default=None, max_length=100)


class AddWorkNoteInput(AdapterInput):
    incident_number: IncidentNumber
    note: str = Field(..., min_length=1, max_length=4000)


class AddWorkNoteOutput(AdapterOutput):
    incident_number: IncidentNumber
    note_id: SafeId


# --- pagerduty ---


class TriggerPageInput(AdapterInput):
    service_id: str = Field(..., pattern=PAGERDUTY_SERVICE_PATTERN)
    summary: str = Field(..., min_length=3, max_length=1024)
    severity: PageSeverityEnum
    dedup_key: str = Field(..., pattern=DEDUP_KEY_PATTERN)


class TriggerPageOutput(AdapterOutput):
    dedup_key: str = Field(..., pattern=DEDUP_KEY_PATTERN)
    accepted: bool


# --- shell_exec (generic sandboxed command execution for ingestion command steps) ---


class ShellExecInput(AdapterInput):
    target_host: Optional[HostName] = None
    command_template: str = Field(..., min_length=1, max_length=2000)
    shell: str = Field(default="powershell", pattern=r"^(powershell|cmd|sh|bash)$")
    resolved_params: Dict[str, Any] = Field(default_factory=dict)


class ShellExecOutput(AdapterOutput):
    command: str = Field(..., max_length=2000)
    shell: str = Field(..., max_length=32)
    target_host: Optional[str] = None
    exit_code: int
    stdout: str = Field(default="", max_length=16384)
    stderr: str = Field(default="", max_length=4096)
    mode: str = Field(default="mock", max_length=16)
    parsed_fields: Dict[str, Any] = Field(default_factory=dict)


# --- solandra (ingestion CoreID / directory / ticketing tool calls) ---


class SolandraSearchUserInput(AdapterInput):
    employee_id: SafeId


class SolandraSearchUserOutput(AdapterOutput):
    user_id: SafeId
    employee_id: SafeId
    status: str = Field(..., min_length=1, max_length=64)


class SolandraVerifyIdentityInput(AdapterInput):
    user_id: SafeId
    employee_id: SafeId
    manager_name: str = Field(..., min_length=1, max_length=120)
    department: str = Field(..., min_length=1, max_length=120)
    phone_last4: str = Field(..., pattern=r"^\d{4}$")


class SolandraVerifyIdentityOutput(AdapterOutput):
    verified: bool
    user_id: SafeId


class SolandraTempPasswordInput(AdapterInput):
    user_id: SafeId


class SolandraTempPasswordOutput(AdapterOutput):
    user_id: SafeId
    reset_completed: bool
    temporary_password: str = Field(..., min_length=1, max_length=128)


class SolandraResolveTicketInput(AdapterInput):
    ticket_id: SafeId
    resolution_note: str = Field(..., min_length=1, max_length=1000)


class SolandraResolveTicketOutput(AdapterOutput):
    ticket_id: SafeId
    status: str = Field(..., min_length=1, max_length=64)


# --- email ---


class SendEmailInput(AdapterInput):
    to_email: str = Field(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    subject: str = Field(..., min_length=1, max_length=300)
    body: str = Field(..., min_length=1, max_length=4000)


class SendEmailOutput(AdapterOutput):
    to_email: str = Field(..., max_length=200)
    message_id: SafeId
    sent: bool


# --- external_tool (extensible typed fallback for future ingestion tool_call platforms) ---


class ExternalToolInput(AdapterInput):
    platform: str = Field(..., pattern=r"^[a-zA-Z0-9_-]{2,48}$")
    function_name: str = Field(..., pattern=r"^[a-zA-Z0-9_.-]{2,64}$")
    inputs: Dict[str, Any] = Field(default_factory=dict)


class ExternalToolOutput(AdapterOutput):
    platform: str = Field(..., max_length=48)
    function_name: str = Field(..., max_length=64)
    status: str = Field(..., max_length=64)
    result: Dict[str, Any] = Field(default_factory=dict)


AdapterSchemaPair = Tuple[Type[AdapterInput], Type[AdapterOutput]]

ADAPTER_SCHEMAS: Dict[Tuple[str, str], AdapterSchemaPair] = {
    ("winrm_jea", "get_service"): (GetServiceInput, GetServiceOutput),
    ("winrm_jea", "restart_service"): (RestartServiceInput, RestartServiceOutput),
    ("winrm_jea", "nslookup"): (NslookupInput, NslookupOutput),
    ("winrm_jea", "flush_dns"): (FlushDnsInput, FlushDnsOutput),
    ("monitoring", "check_sql"): (CheckSqlInput, CheckSqlOutput),
    ("backup_api", "agent_health"): (AgentHealthInput, AgentHealthOutput),
    ("backup_api", "get_job_status"): (GetJobStatusInput, GetJobStatusOutput),
    ("backup_api", "run_backup"): (RunBackupInput, RunBackupOutput),
    ("servicenow", "get_incident"): (GetIncidentInput, GetIncidentOutput),
    ("servicenow", "add_work_note"): (AddWorkNoteInput, AddWorkNoteOutput),
    ("pagerduty", "trigger_page"): (TriggerPageInput, TriggerPageOutput),
    ("shell_exec", "run_readonly"): (ShellExecInput, ShellExecOutput),
    ("shell_exec", "run_mutating"): (ShellExecInput, ShellExecOutput),
    ("solandra", "search_user"): (SolandraSearchUserInput, SolandraSearchUserOutput),
    ("solandra", "verify_caller_identity"): (SolandraVerifyIdentityInput, SolandraVerifyIdentityOutput),
    ("solandra", "generate_temporary_password"): (SolandraTempPasswordInput, SolandraTempPasswordOutput),
    ("solandra", "resolve_ticket"): (SolandraResolveTicketInput, SolandraResolveTicketOutput),
    ("email", "send_email"): (SendEmailInput, SendEmailOutput),
    ("external_tool", "invoke_readonly"): (ExternalToolInput, ExternalToolOutput),
    ("external_tool", "invoke_mutating"): (ExternalToolInput, ExternalToolOutput),
}


def get_adapter_schemas(tool_name: str, operation: str) -> AdapterSchemaPair:
    """Return (input model, output model) for an operation, failing closed if none exists."""
    pair = ADAPTER_SCHEMAS.get((tool_name, operation))
    if pair is None:
        raise ToolContractError(f"NO_ADAPTER_SCHEMA: No typed schema for '{tool_name}.{operation}'")
    return pair


def validate_adapter_input(tool_name: str, operation: str, params: Dict[str, Any]) -> AdapterInput:
    """Validate step parameters against the operation's input model.

    Raises ToolContractError for an unknown operation and pydantic.ValidationError
    for bad parameters. Both are ValueError subclasses.
    """
    input_model, _ = get_adapter_schemas(tool_name, operation)
    return input_model.model_validate(params)


def validate_adapter_output(tool_name: str, operation: str, data: Dict[str, Any]) -> AdapterOutput:
    """Validate an adapter's raw reply against the operation's output model."""
    _, output_model = get_adapter_schemas(tool_name, operation)
    return output_model.model_validate(data)


def export_json_schemas() -> Dict[str, Dict[str, Any]]:
    """JSON Schemas for every operation, keyed 'tool.operation', for docs and contract tests."""
    return {
        f"{tool}.{op}": {
            "input": in_model.model_json_schema(),
            "output": out_model.model_json_schema(),
        }
        for (tool, op), (in_model, out_model) in sorted(ADAPTER_SCHEMAS.items())
    }
