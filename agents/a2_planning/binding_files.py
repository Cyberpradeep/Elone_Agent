"""Approved step-binding files for Hub SOPs (bindings/<SOP_ID>/<version>.yaml).

Hub SOP steps are plain language: they name no tool. The engine may only run a Hub step
that two people (a process owner and a security reviewer) have bound to a registered,
typed tool operation in a reviewed file under bindings/. A step nobody should automate is
bound as manual and becomes a hand-over to a person.

Every rule fails closed and refuses the whole plan:
  a) the file's canonical_sha256 must equal the fetched SOP's (the SOP changed otherwise);
  b) every Hub step appears exactly once in the file, no missing or extra step;
  c) the two approvers differ and are listed for the SOP's tenant in bindings/APPROVERS.yaml;
  d) every bound tool/op is registered, installed and has its scopes granted;
  e) shell_exec bindings use only the read-only shell allowlist.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agents.a2_planning.bindings import BindingRegistry, compute_binding_hash
from contracts.plan import (
    HUMAN_HANDOVER_OPERATION,
    HUMAN_HANDOVER_TOOL,
    ParameterBinding,
    ParameterSourceEnum,
    StepBinding,
)
from contracts.sop import SOP_ID_PATTERN, SignedSOPPayload
from shared.environment import current_env, is_dev
from tools.adapters.base import AdapterError
from tools.adapters.shell_common import check_shell_command_or_raise
from tools.registry.registry import ToolAccessStatusEnum, ToolRegistry

logger = logging.getLogger(__name__)

APPROVERS_FILE_NAME = "APPROVERS.yaml"
MAX_BINDING_FILE_BYTES = 256 * 1024
_VERSION_PATTERN = r"^\d+\.\d+\.\d+$"
_APPROVER_PATTERN = r"^[A-Za-z0-9._@+-]{3,128}$"
_SAMPLE_PLACEHOLDER_VALUE = "example-host"
_TPL_RE = re.compile(r"\{\{\s*(?:entities|variables)\.[A-Za-z0-9_.-]+\s*\}\}")

# Registry access results that mean "this tool/op is not registered or not authorised".
_REFUSED_ACCESS = {
    ToolAccessStatusEnum.UNREGISTERED_TOOL,
    ToolAccessStatusEnum.UNREGISTERED_OPERATION,
    ToolAccessStatusEnum.TOOL_MISSING,
    ToolAccessStatusEnum.TOOL_NOT_AUTHORISED,
}


class BindingFileError(Exception):
    """A binding file or the approvers file is missing, malformed or breaks a rule."""


class BindingRefusedError(BindingFileError):
    """The plan for a Hub SOP is refused because its binding file fails a rule."""


# --- file schema ---------------------------------------------------------------------


class BoundStep(BaseModel):
    """A Hub step bound to one registered tool operation with typed parameter sources."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: int = Field(..., ge=1)
    tool: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    op: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    params: List[ParameterBinding] = Field(default_factory=list)

    @field_validator("tool")
    @classmethod
    def _not_handover_marker(cls, value: str) -> str:
        if value == HUMAN_HANDOVER_TOOL:
            raise ValueError(f"'{HUMAN_HANDOVER_TOOL}' is reserved: write the step as manual: true")
        return value


class ManualStep(BaseModel):
    """A Hub step a person must do: the run stops there and hands over."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: int = Field(..., ge=1)
    manual: bool
    reason: str = Field(..., min_length=3, max_length=500)

    @field_validator("manual")
    @classmethod
    def _must_be_true(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("manual must be true; bind the step to a tool/op instead")
        return value


StepEntry = Union[BoundStep, ManualStep]


class BindingFile(BaseModel):
    """One reviewed binding file: every step of one Hub SOP version, approved by two people."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sop_id: str = Field(..., pattern=SOP_ID_PATTERN)
    sop_version: str = Field(..., pattern=_VERSION_PATTERN)
    canonical_sha256: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    process_owner_approver: str = Field(..., pattern=_APPROVER_PATTERN)
    security_reviewer_approver: str = Field(..., pattern=_APPROVER_PATTERN)
    approved_at: datetime
    steps: List[StepEntry] = Field(..., min_length=1, max_length=200)

    @field_validator("steps", mode="before")
    @classmethod
    def _parse_steps(cls, value: Any) -> Any:
        """Pick the entry type explicitly so errors name the right fields."""
        if not isinstance(value, list):
            raise ValueError("steps must be a list")
        parsed: List[StepEntry] = []
        for raw in value:
            if not isinstance(raw, dict):
                raise ValueError("each step must be a mapping")
            parsed.append(ManualStep.model_validate(raw) if "manual" in raw else BoundStep.model_validate(raw))
        return parsed

    @model_validator(mode="after")
    def _check_rules(self) -> "BindingFile":
        if self.process_owner_approver.lower() == self.security_reviewer_approver.lower():
            raise ValueError("two-person rule: process_owner_approver and security_reviewer_approver must differ")
        seen: Set[int] = set()
        for entry in self.steps:
            if entry.step in seen:
                raise ValueError(f"step {entry.step} appears more than once")
            seen.add(entry.step)
        for entry in self.steps:
            if isinstance(entry, BoundStep) and entry.tool == "shell_exec":
                check_shell_binding_or_raise(self.sop_id, entry)
        return self


class TenantApprovers(BaseModel):
    """People allowed to approve bindings for one tenant, by role."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    process_owners: List[str] = Field(default_factory=list)
    security_reviewers: List[str] = Field(default_factory=list)

    @field_validator("process_owners", "security_reviewers")
    @classmethod
    def _valid_names(cls, values: List[str]) -> List[str]:
        for name in values:
            if not re.match(_APPROVER_PATTERN, str(name)):
                raise ValueError(f"approver '{name}' is not a valid approver id")
        return values


class ApproversFile(BaseModel):
    """bindings/APPROVERS.yaml. examples_only marks a file of example names: refused outside dev."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    examples_only: bool = False
    tenants: Dict[str, TenantApprovers] = Field(default_factory=dict)


# --- rule e: shell_exec only with the read-only allowlist ----------------------------


def check_shell_binding_or_raise(sop_id: str, entry: BoundStep) -> None:
    """A shell_exec binding must be a read-only run of a fixed, allowlisted command."""
    if entry.op != "run_readonly":
        raise ValueError(f"{sop_id} step {entry.step}: shell_exec may only use run_readonly")
    template = next((p for p in entry.params if p.param_name == "command_template"), None)
    if template is None or template.source != ParameterSourceEnum.SOP_CONSTANT or not template.static_value:
        raise ValueError(
            f"{sop_id} step {entry.step}: shell_exec needs command_template as an SOP_CONSTANT with a value"
        )
    # Placeholders are filled at run time with checked values; check the command shape now.
    sample = _TPL_RE.sub(_SAMPLE_PLACEHOLDER_VALUE, template.static_value)
    try:
        check_shell_command_or_raise(sample)
    except AdapterError as exc:
        raise ValueError(f"{sop_id} step {entry.step}: {exc.code}: {exc.message}") from exc


# --- loading -------------------------------------------------------------------------


def _read_yaml(path: str) -> Any:
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise BindingFileError(f"Cannot read '{os.path.basename(path)}': {type(exc).__name__}") from exc
    if size > MAX_BINDING_FILE_BYTES:
        raise BindingFileError(f"'{os.path.basename(path)}' is larger than {MAX_BINDING_FILE_BYTES} bytes")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BindingFileError(f"'{os.path.basename(path)}' is not valid YAML: {type(exc).__name__}") from exc


def _short_errors(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(x) for x in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
    return "; ".join(parts)


def load_binding_file(path: str) -> BindingFile:
    """Parse one binding file strictly (unknown keys are an error)."""
    data = _read_yaml(path)
    if not isinstance(data, dict):
        raise BindingFileError(f"'{os.path.basename(path)}' must be a YAML mapping")
    try:
        return BindingFile.model_validate(data)
    except ValidationError as exc:
        raise BindingFileError(f"'{os.path.basename(path)}' is invalid: {_short_errors(exc)}") from exc


def load_approvers_file(path: str) -> ApproversFile:
    """Parse bindings/APPROVERS.yaml strictly."""
    data = _read_yaml(path)
    if not isinstance(data, dict):
        raise BindingFileError(f"'{APPROVERS_FILE_NAME}' must be a YAML mapping")
    try:
        return ApproversFile.model_validate(data)
    except ValidationError as exc:
        raise BindingFileError(f"'{APPROVERS_FILE_NAME}' is invalid: {_short_errors(exc)}") from exc


def to_step_bindings(binding_file: BindingFile) -> List[StepBinding]:
    """One StepBinding per step, with its binding_hash computed over the approved content."""
    out: List[StepBinding] = []
    for entry in sorted(binding_file.steps, key=lambda e: e.step):
        if isinstance(entry, ManualStep):
            tool, op, params = HUMAN_HANDOVER_TOOL, HUMAN_HANDOVER_OPERATION, []
        else:
            tool, op, params = entry.tool, entry.op, list(entry.params)
        binding_hash = compute_binding_hash(
            binding_file.sop_id, binding_file.sop_version, entry.step, tool, op, params,
            binding_file.process_owner_approver, binding_file.security_reviewer_approver,
        )
        out.append(StepBinding(
            sop_id=binding_file.sop_id, sop_version=binding_file.sop_version, step_number=entry.step,
            tool_name=tool, operation=op, parameter_bindings=params,
            process_owner_approver=binding_file.process_owner_approver,
            security_reviewer_approver=binding_file.security_reviewer_approver,
            binding_hash=binding_hash,
        ))
    return out


# --- rules checked against the fetched SOP -------------------------------------------


def hub_step_numbers(sop: SignedSOPPayload) -> List[int]:
    """Step numbers ('n') of a Hub canonical SOP, refusing a malformed or duplicated list."""
    raw_steps = sop.body_json.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise BindingRefusedError(f"SOP {sop.sop.sop_id} has no steps")
    numbers: List[int] = []
    for raw in raw_steps:
        n = raw.get("n") if isinstance(raw, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise BindingRefusedError(f"SOP {sop.sop.sop_id} has a step without a valid number 'n'")
        numbers.append(n)
    if len(set(numbers)) != len(numbers):
        raise BindingRefusedError(f"SOP {sop.sop.sop_id} lists the same step number twice")
    return numbers


def check_approvers_or_raise(binding_file: BindingFile, tenant_id: str, approvers: Optional[ApproversFile]) -> None:
    """Rule c: two different approvers, both listed for this tenant in APPROVERS.yaml."""
    where = f"{binding_file.sop_id} v{binding_file.sop_version}"
    if approvers is None:
        raise BindingRefusedError(f"{where}: {APPROVERS_FILE_NAME} is missing; no approver can be trusted")
    if approvers.examples_only and not is_dev():
        raise BindingRefusedError(
            f"{where}: {APPROVERS_FILE_NAME} holds example approvers only and is refused in ELONE_ENV={current_env().value}"
        )
    tenant = approvers.tenants.get(tenant_id)
    if tenant is None:
        raise BindingRefusedError(f"{where}: no approvers are listed for tenant '{tenant_id}'")
    if binding_file.process_owner_approver not in tenant.process_owners:
        raise BindingRefusedError(
            f"{where}: process owner '{binding_file.process_owner_approver}' is not listed for tenant '{tenant_id}'"
        )
    if binding_file.security_reviewer_approver not in tenant.security_reviewers:
        raise BindingRefusedError(
            f"{where}: security reviewer '{binding_file.security_reviewer_approver}' is not listed for tenant '{tenant_id}'"
        )


def check_tools_or_raise(binding_file: BindingFile, tool_registry: ToolRegistry) -> None:
    """Rule d: every bound tool/op is registered, installed and authorised."""
    for entry in binding_file.steps:
        if isinstance(entry, ManualStep):
            continue
        access = tool_registry.check_access(entry.tool, entry.op)
        if access.status in _REFUSED_ACCESS:
            missing = f" (missing scopes: {', '.join(access.missing_scopes)})" if access.missing_scopes else ""
            raise BindingRefusedError(
                f"{binding_file.sop_id} step {entry.step}: {entry.tool}.{entry.op} refused: "
                f"{access.status.value}{missing}"
            )


def validate_binding_for_sop(
    binding_file: BindingFile,
    sop: SignedSOPPayload,
    approvers: Optional[ApproversFile],
    tool_registry: ToolRegistry,
) -> None:
    """Apply rules a)-d) against the SOP just fetched and verified from the Hub (e is checked at load)."""
    ref = sop.sop
    if (binding_file.sop_id, binding_file.sop_version) != (ref.sop_id, ref.version):
        raise BindingRefusedError(
            f"Binding file is for {binding_file.sop_id} v{binding_file.sop_version}, "
            f"but the Hub returned {ref.sop_id} v{ref.version}"
        )
    if binding_file.canonical_sha256 != sop.canonical_sha256:
        raise BindingRefusedError(
            f"SOP changed since bindings were approved: {ref.sop_id} v{ref.version} has hash "
            f"{sop.canonical_sha256[:12]}..., the binding file approved {binding_file.canonical_sha256[:12]}..."
        )
    hub_steps = set(hub_step_numbers(sop))
    bound_steps = {entry.step for entry in binding_file.steps}
    missing, extra = sorted(hub_steps - bound_steps), sorted(bound_steps - hub_steps)
    if missing or extra:
        raise BindingRefusedError(
            f"Binding file for {ref.sop_id} v{ref.version} does not match the SOP's steps "
            f"(missing: {missing or 'none'}, extra: {extra or 'none'})"
        )
    check_approvers_or_raise(binding_file, ref.tenant_id, approvers)
    check_tools_or_raise(binding_file, tool_registry)


# --- the set of binding files in a directory -----------------------------------------


class ApprovedBindingSet:
    """All binding files under one bindings/ directory, loaded once and checked per plan.

    A file that fails to load does not stop the engine: plans for that SOP are refused
    with the load error. Thread-safe: plans for different runs may be built concurrently.
    """

    def __init__(
        self,
        files: Mapping[Tuple[str, str], BindingFile],
        approvers: Optional[ApproversFile],
        load_errors: Optional[Mapping[Tuple[str, str], str]] = None,
        approvers_error: Optional[str] = None,
    ):
        self._files: Dict[Tuple[str, str], BindingFile] = dict(files)
        self._errors: Dict[Tuple[str, str], str] = dict(load_errors or {})
        self._approvers = approvers
        self._approvers_error = approvers_error
        self._lock = threading.Lock()

    @classmethod
    def load_directory(cls, directory: str) -> "ApprovedBindingSet":
        """Load bindings/<SOP_ID>/<version>.yaml files and bindings/APPROVERS.yaml."""
        files: Dict[Tuple[str, str], BindingFile] = {}
        errors: Dict[Tuple[str, str], str] = {}
        approvers: Optional[ApproversFile] = None
        approvers_error: Optional[str] = None
        if not os.path.isdir(directory):
            raise BindingFileError("The bindings directory does not exist")

        approvers_path = os.path.join(directory, APPROVERS_FILE_NAME)
        if os.path.isfile(approvers_path):
            try:
                approvers = load_approvers_file(approvers_path)
            except BindingFileError as exc:
                approvers_error = str(exc)
                logger.error("Approvers file refused: %s", exc)
        else:
            approvers_error = f"{APPROVERS_FILE_NAME} is missing"

        for sop_dir in sorted(os.listdir(directory)):
            sop_path = os.path.join(directory, sop_dir)
            if not os.path.isdir(sop_path):
                continue
            for name in sorted(os.listdir(sop_path)):
                if not name.endswith((".yaml", ".yml")):
                    continue
                version = name.rsplit(".", 1)[0]
                key = (sop_dir, version)
                try:
                    bf = load_binding_file(os.path.join(sop_path, name))
                except BindingFileError as exc:
                    errors[key] = str(exc)
                    logger.error("Binding file refused for %s v%s: %s", sop_dir, version, exc)
                    continue
                if (bf.sop_id, bf.sop_version) != key:
                    errors[key] = (
                        f"File bindings/{sop_dir}/{name} declares {bf.sop_id} v{bf.sop_version}; "
                        "the path must be bindings/<SOP_ID>/<version>.yaml"
                    )
                    logger.error("Binding file refused: %s", errors[key])
                    continue
                files[key] = bf
        logger.info("Loaded %d binding file(s), refused %d", len(files), len(errors))
        return cls(files, approvers, errors, approvers_error)

    def get(self, sop_id: str, sop_version: str) -> BindingFile:
        """The binding file for one SOP version, or BindingRefusedError naming why there is none."""
        key = (sop_id, sop_version)
        if key in self._errors:
            raise BindingRefusedError(f"Binding file for {sop_id} v{sop_version} was refused: {self._errors[key]}")
        bf = self._files.get(key)
        if bf is None:
            raise BindingRefusedError(
                f"No approved binding file for {sop_id} v{sop_version} (expected bindings/{sop_id}/{sop_version}.yaml)"
            )
        return bf

    def approve_plan_bindings(
        self,
        sop: SignedSOPPayload,
        binding_registry: BindingRegistry,
        tool_registry: ToolRegistry,
    ) -> BindingFile:
        """Check rules a)-d) for a fetched SOP, then register its bindings (not dev-only)."""
        bf = self.get(sop.sop.sop_id, sop.sop.version)
        if self._approvers is None and self._approvers_error:
            raise BindingRefusedError(f"{bf.sop_id} v{bf.sop_version}: {self._approvers_error}")
        validate_binding_for_sop(bf, sop, self._approvers, tool_registry)
        with self._lock:
            for binding in to_step_bindings(bf):
                binding_registry.register(binding, dev_only=False)
        return bf
