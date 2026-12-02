"""SOP Execution Engine Shared Contracts Package.

The single source of truth for state models, issue definitions,
governance references, deterministic plans, policy evaluation,
approvals, and cryptographic audit hashing.
"""

from contracts.canonical import compute_canonical_hash, to_canonical_json
from contracts.state import (
    EngineStateEnum,
    VALID_TRANSITIONS,
    is_valid_transition,
    validate_transition_or_raise,
)
from contracts.issue import (
    Issue,
    IssuePriorityEnum,
    IssueSourceEnum,
)
from contracts.audit import (
    AuditEvent,
    AuditEventTypeEnum,
    GENESIS_HASH,
)
from contracts.sop import (
    SOPClassificationEnum,
    SOPReference,
    SOPStatusEnum,
    SignedSOPPayload,
)
from contracts.policy import (
    EnvironmentEnum,
    PolicyDecision,
    RiskLevelEnum,
    evaluate_step_risk,
)
from contracts.plan import (
    ExecutionPlan,
    ExecutionStep,
    ParameterBinding,
    ParameterSourceEnum,
    StepBinding,
)
from contracts.approval import (
    ApprovalRecord,
    ApprovalRequest,
    ApprovalStatusEnum,
    validate_approval_governance,
)
from contracts.tools import (
    OperationSpec,
    ToolContractError,
    ToolSpec,
)
from contracts.adapters import (
    ADAPTER_SCHEMAS,
    AdapterInput,
    AdapterOutput,
    export_json_schemas,
    get_adapter_schemas,
    validate_adapter_input,
    validate_adapter_output,
)
from contracts.execution import (
    REDACTED,
    Evidence,
    EvidenceKindEnum,
    InvocationOutcomeEnum,
    StepExecutionResult,
    StepStatusEnum,
    ToolInvocation,
    compute_idempotency_key,
    find_unredacted_secrets,
)
from contracts.discovery import (
    DiscoveryReport,
    ResourceLease,
    StepDiscovery,
    TargetStatusEnum,
)
from contracts.verification import (
    VerificationMethodEnum,
    VerificationResult,
    VerificationStatusEnum,
)

__version__ = "1.0.0"

__all__ = [
    "__version__",
    # Canonical
    "to_canonical_json",
    "compute_canonical_hash",
    # State
    "EngineStateEnum",
    "VALID_TRANSITIONS",
    "is_valid_transition",
    "validate_transition_or_raise",
    # Issue
    "Issue",
    "IssuePriorityEnum",
    "IssueSourceEnum",
    # Audit
    "AuditEvent",
    "AuditEventTypeEnum",
    "GENESIS_HASH",
    # SOP
    "SOPClassificationEnum",
    "SOPReference",
    "SOPStatusEnum",
    "SignedSOPPayload",
    # Policy
    "EnvironmentEnum",
    "PolicyDecision",
    "RiskLevelEnum",
    "evaluate_step_risk",
    # Plan
    "ExecutionPlan",
    "ExecutionStep",
    "ParameterBinding",
    "ParameterSourceEnum",
    "StepBinding",
    # Approval
    "ApprovalRecord",
    "ApprovalRequest",
    "ApprovalStatusEnum",
    "validate_approval_governance",
    # Tools
    "OperationSpec",
    "ToolContractError",
    "ToolSpec",
    # Adapters
    "ADAPTER_SCHEMAS",
    "AdapterInput",
    "AdapterOutput",
    "export_json_schemas",
    "get_adapter_schemas",
    "validate_adapter_input",
    "validate_adapter_output",
    # Execution
    "REDACTED",
    "Evidence",
    "EvidenceKindEnum",
    "InvocationOutcomeEnum",
    "StepExecutionResult",
    "StepStatusEnum",
    "ToolInvocation",
    # Discovery
    "DiscoveryReport",
    "ResourceLease",
    "StepDiscovery",
    "TargetStatusEnum",
    "compute_idempotency_key",
    "find_unredacted_secrets",
    # Verification
    "VerificationMethodEnum",
    "VerificationResult",
    "VerificationStatusEnum",
]
