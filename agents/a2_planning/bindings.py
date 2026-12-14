"""Pre-Approved Step-to-Tool Binding Registry with Two-Person Approval.

Enforces:
- Edge Case 27: Unapproved step-to-tool binding halts planning with security error.
- Two-Person Approval Rule: process_owner_approver != security_reviewer_approver.
- Cryptographic binding hash verification via RFC 8785 canonical JSON.
- Dev-only bindings (markdown-loaded SOPs and the built-in pilot fixtures, whose approvers
  are not real Hub approvals) are refused outside ELONE_ENV=dev.
"""

import logging
from typing import Dict, List, Optional, Set, Tuple
from contracts.canonical import compute_canonical_hash, to_canonical_json
from contracts.plan import ParameterBinding, ParameterSourceEnum, StepBinding
from shared.environment import current_env, is_dev

logger = logging.getLogger(__name__)


class UnapprovedStepBindingError(Exception):
    """Raised when an unapproved or tampered step binding is encountered."""
    pass


def compute_binding_hash(
    sop_id: str,
    sop_version: str,
    step_number: int,
    tool_name: str,
    operation: str,
    parameter_bindings: List[ParameterBinding],
    process_owner_approver: str,
    security_reviewer_approver: str,
) -> str:
    """Computes authoritative SHA-256 hash for approved step-to-tool binding."""
    canonical_payload = {
        "sop_id": sop_id,
        "sop_version": sop_version,
        "step_number": step_number,
        "tool_name": tool_name,
        "operation": operation,
        "parameter_bindings": [pb.model_dump(mode="json") for pb in parameter_bindings],
        "process_owner_approver": process_owner_approver,
        "security_reviewer_approver": security_reviewer_approver,
    }
    return compute_canonical_hash(canonical_payload)


class BindingRegistry:
    """Registry of two-person approved step-to-tool bindings."""

    def __init__(self, register_defaults: bool = True):
        # Key: (sop_id, sop_version, step_number)
        self._bindings: Dict[Tuple[str, str, int], StepBinding] = {}
        self._dev_only: Set[Tuple[str, str, int]] = set()
        if register_defaults:
            if is_dev():
                self._register_pilot_bindings()
            else:
                logger.warning("Pilot fixture bindings are dev-only; not registered in ELONE_ENV=%s",
                               current_env().value)

    def register(self, binding: StepBinding, *, dev_only: bool = False) -> None:
        """Register an approved step binding, strictly validating two-person governance.

        dev_only marks a binding whose approvals did not come from the Hub (markdown files,
        pilot fixtures); such a binding is refused outside dev.
        """
        if dev_only and not is_dev():
            raise UnapprovedStepBindingError(
                f"Dev-only binding for {binding.sop_id} step {binding.step_number} is refused in "
                f"ELONE_ENV={current_env().value}"
            )
        self.verify_binding_approval_or_raise(binding)
        key = (binding.sop_id, binding.sop_version, binding.step_number)
        self._bindings[key] = binding
        if dev_only:
            self._dev_only.add(key)
        else:
            self._dev_only.discard(key)

    def get(self, sop_id: str, sop_version: str, step_number: int) -> Optional[StepBinding]:
        """Retrieve pre-approved binding, or None if not registered (dev-only bindings count only in dev)."""
        key = (sop_id, sop_version, step_number)
        if key in self._dev_only and not is_dev():
            return None
        return self._bindings.get(key)

    def verify_binding_approval_or_raise(self, binding: StepBinding) -> None:
        """Verify two-person approval and canonical hash integrity."""
        # 1. Two-person rule: distinct approvers required
        if not binding.process_owner_approver or not binding.security_reviewer_approver:
            raise UnapprovedStepBindingError(
                f"Step binding for {binding.sop_id} step {binding.step_number} is missing required approvers"
            )
        if binding.process_owner_approver == binding.security_reviewer_approver:
            raise UnapprovedStepBindingError(
                f"Two-person rule violation for {binding.sop_id} step {binding.step_number}: "
                f"process owner '{binding.process_owner_approver}' cannot self-approve as security reviewer"
            )

        # 2. Canonical hash verification
        expected_hash = compute_binding_hash(
            sop_id=binding.sop_id,
            sop_version=binding.sop_version,
            step_number=binding.step_number,
            tool_name=binding.tool_name,
            operation=binding.operation,
            parameter_bindings=binding.parameter_bindings,
            process_owner_approver=binding.process_owner_approver,
            security_reviewer_approver=binding.security_reviewer_approver,
        )
        if binding.binding_hash != expected_hash:
            raise UnapprovedStepBindingError(
                f"Binding hash mismatch for {binding.sop_id} step {binding.step_number}: "
                f"expected '{expected_hash}', got '{binding.binding_hash}'"
            )

    def _register_fixture(self, binding: StepBinding) -> None:
        """Pilot fixtures name example approvers, not real Hub approvals: dev-only."""
        self.register(binding, dev_only=True)

    def _register_pilot_bindings(self) -> None:
        """Pre-register default pre-approved bindings for pilot SOPs."""
        # SOP-WIN-014: Print Spooler (Step 1: Inspect, Step 2: Restart)
        b1_params = [
            ParameterBinding(
                param_name="name",
                source=ParameterSourceEnum.SOP_CONSTANT,
                source_key="name",
                static_value="Spooler",
            ),
            ParameterBinding(
                param_name="target_host",
                source=ParameterSourceEnum.TICKET_ENTITY,
                source_key="hostname",
            ),
        ]
        h1 = compute_binding_hash("SOP-WIN-014", "1.0.0", 1, "winrm_jea", "get_service", b1_params, "lead_ops@northwind.com", "sec_reviewer@northwind.com")
        self._register_fixture(StepBinding(
            sop_id="SOP-WIN-014", sop_version="1.0.0", step_number=1, tool_name="winrm_jea",
            operation="get_service", parameter_bindings=b1_params,
            process_owner_approver="lead_ops@northwind.com", security_reviewer_approver="sec_reviewer@northwind.com",
            binding_hash=h1,
        ))

        b2_params = [
            ParameterBinding(
                param_name="name",
                source=ParameterSourceEnum.SOP_CONSTANT,
                source_key="name",
                static_value="Spooler",
            ),
            ParameterBinding(
                param_name="target_host",
                source=ParameterSourceEnum.TICKET_ENTITY,
                source_key="hostname",
            ),
        ]
        h2 = compute_binding_hash("SOP-WIN-014", "1.0.0", 2, "winrm_jea", "restart_service", b2_params, "lead_ops@northwind.com", "sec_reviewer@northwind.com")
        self._register_fixture(StepBinding(
            sop_id="SOP-WIN-014", sop_version="1.0.0", step_number=2, tool_name="winrm_jea",
            operation="restart_service", parameter_bindings=b2_params,
            process_owner_approver="lead_ops@northwind.com", security_reviewer_approver="sec_reviewer@northwind.com",
            binding_hash=h2,
        ))

        # SOP-NET-006: DNS Resolution Remediation (INC-2042)
        net_specs = [
            (1, "nslookup", [
                ParameterBinding(param_name="target", source=ParameterSourceEnum.SOP_CONSTANT, source_key="target", static_value="gateway.local"),
                ParameterBinding(param_name="target_host", source=ParameterSourceEnum.TICKET_ENTITY, source_key="hostname"),
            ]),
            (2, "flush_dns", [
                ParameterBinding(param_name="target_host", source=ParameterSourceEnum.TICKET_ENTITY, source_key="hostname"),
            ]),
        ]
        for step_num, op, params in net_specs:
            h = compute_binding_hash("SOP-NET-006", "1.0.0", step_num, "winrm_jea", op, params, "lead_ops@northwind.com", "sec_reviewer@northwind.com")
            self._register_fixture(StepBinding(
                sop_id="SOP-NET-006", sop_version="1.0.0", step_number=step_num, tool_name="winrm_jea",
                operation=op, parameter_bindings=params,
                process_owner_approver="lead_ops@northwind.com", security_reviewer_approver="sec_reviewer@northwind.com",
                binding_hash=h,
            ))
