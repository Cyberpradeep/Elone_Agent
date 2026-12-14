"""Hub-Side Ingestion Markdown (.md + YAML) SOP Compiler & Loader.

Parses approved YAML-frontmatter Markdown playbooks produced by the Ingestion
Pipeline (or stored in knowledge_base/sops/**/*.md), enforces command AST
allowlisting and prompt sanitization at Hub ingest time, and compiles each
playbook into canonical body JSON + two-person StepBindings so MockHubService
can serve Ed25519-signed payloads without the Execution Engine touching disk.

Dev only (ELONE_ENV=dev). Approvers are never invented and never taken from the
SOP file itself (a file cannot approve itself): the caller must name two distinct,
real approvers. Bindings compiled here are registered as dev-only.
"""

from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import frontmatter

from agents.a2_planning.bindings import compute_binding_hash
from contracts.adapters import ADAPTER_SCHEMAS
from contracts.plan import ParameterBinding, ParameterSourceEnum, StepBinding
from contracts.sop import SOPClassificationEnum, SOP_ID_PATTERN
from execution_tools.ast_sandbox import (
    ALLOWED_COMMAND_ROOTS,
    extract_command_roots,
    scan_commands_for_ast_threats,
)
from hub_security.sanitizer import escape_prompt_delimiters
from shared.environment import require_dev

logger = logging.getLogger(__name__)

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*(entities|variables)\.([A-Za-z0-9_.-]+)\s*\}\}")

_READONLY_COMMAND_ROOTS = {
    "test-connection", "test-netconnection", "ping", "tracert", "traceroute",
    "nslookup", "ipconfig", "ifconfig", "netstat", "dig", "host", "resolve-dnsname",
    "get-service", "get-process", "tasklist", "reg", "query", "find", "findstr",
    "get-eventlog", "get-winevent", "get-hotfix", "get-wmiobject", "get-ciminstance",
    "whoami", "id", "hostname", "uname", "uptime", "systeminfo", "gpresult",
    "get-aduser", "get-adcomputer", "get-adgroup", "dsquery", "get-netadapter",
    "get-netipaddress", "get-netipconfiguration", "get-netroute",
    "get-dnsclientserveraddress", "get-childitem", "get-item", "get-itemproperty",
    "get-content", "test-path", "where-object", "select-object", "out-string",
    "write-output", "echo", "grep", "cat", "head", "tail", "wc", "diff",
    "sort", "uniq", "curl", "wget",
}

_READONLY_FUNCTION_PREFIXES = (
    "get_", "search_", "list_", "read_", "check_", "verify_", "inspect_",
    "query_", "fetch_", "find_", "lookup_", "status", "health", "describe_",
)


class MarkdownSOPCompileError(ValueError):
    """Raised when an ingestion .md playbook fails schema or safety compilation."""


@dataclass
class CompiledMarkdownSOP:
    """Hub-ready representation of an approved Ingestion .md SOP playbook."""

    sop_id: str
    version: str
    title: str
    classification: SOPClassificationEnum
    tenant_id: str
    description: Optional[str]
    trigger_words: List[str]
    required_entities: List[str]
    category: Optional[str]
    body_json: Dict[str, Any]
    step_bindings: List[StepBinding] = field(default_factory=list)
    source_path: Optional[str] = None


def _parse_classification(raw_value: Any) -> SOPClassificationEnum:
    val = str(raw_value or "INTERNAL").strip().upper()
    try:
        return SOPClassificationEnum(val)
    except ValueError:
        return SOPClassificationEnum.INTERNAL


def _normalize_sem_ver(raw_ver: Any) -> str:
    ver = str(raw_ver or "1.0.0").strip()
    if re.match(r"^\d+\.\d+\.\d+$", ver):
        return ver
    if re.match(r"^\d+\.\d+$", ver):
        return f"{ver}.0"
    if re.match(r"^\d+$", ver):
        return f"{ver}.0.0"
    return "1.0.0"


def _is_readonly_command(command: str) -> bool:
    roots = extract_command_roots(command)
    if not roots:
        return False
    lowered = command.lower()
    if re.search(r"\breg(?:\.exe)?\s+(?:add|delete|copy|import|restore|unload)\b", lowered):
        return False
    if re.search(r"\bsc(?:\.exe)?\s+(?:start|stop|config|create|delete)\b", lowered):
        return False
    if re.search(r"\bnet\s+(?:start|stop|user|localgroup)\b", lowered):
        return False
    if re.search(r"\bcurl\b.*\s-(?:X\s*(?:POST|PUT|DELETE|PATCH)|d|F|--data)\b", command):
        return False
    return all(root in _READONLY_COMMAND_ROOTS for root in roots)


def _extract_placeholder_bindings(
    text: str,
    prefix: str,
) -> List[ParameterBinding]:
    seen = set()
    bindings: List[ParameterBinding] = []
    for scope, key in _TEMPLATE_VAR_RE.findall(text or ""):
        param_name = f"{prefix}.{key}"
        if param_name in seen:
            continue
        seen.add(param_name)
        source = (
            ParameterSourceEnum.TICKET_ENTITY
            if scope == "entities"
            else ParameterSourceEnum.PREVIOUS_STEP_OUTPUT
        )
        bindings.append(
            ParameterBinding(
                param_name=param_name,
                source=source,
                source_key=key,
            )
        )
    return bindings


def _binding_for_value(param_name: str, raw_value: Any) -> ParameterBinding:
    text = str(raw_value if raw_value is not None else "")
    match = _TEMPLATE_VAR_RE.fullmatch(text.strip())
    if match:
        scope, key = match.groups()
        source = (
            ParameterSourceEnum.TICKET_ENTITY
            if scope == "entities"
            else ParameterSourceEnum.PREVIOUS_STEP_OUTPUT
        )
        return ParameterBinding(param_name=param_name, source=source, source_key=key)
    return ParameterBinding(
        param_name=param_name,
        source=ParameterSourceEnum.SOP_CONSTANT,
        source_key=param_name.rsplit(".", 1)[-1],
        static_value=text,
    )


def _compile_command_step(
    raw_step: Dict[str, Any],
    required_entities: List[str],
) -> Tuple[str, str, List[ParameterBinding]]:
    cmd = str(raw_step.get("command") or "").strip()
    if not cmd:
        raise MarkdownSOPCompileError("Command step is missing a 'command' value")

    threats = scan_commands_for_ast_threats([cmd])
    if threats:
        raise MarkdownSOPCompileError(
            f"Security AST violation in command '{cmd}': {threats[0].get('description')}"
        )

    roots = extract_command_roots(cmd)
    disallowed = [r for r in roots if r not in ALLOWED_COMMAND_ROOTS]
    if disallowed:
        raise MarkdownSOPCompileError(
            f"Command root(s) {disallowed} not in ALLOWED_COMMAND_ROOTS"
        )

    operation = "run_readonly" if _is_readonly_command(cmd) else "run_mutating"
    shell = str(raw_step.get("shell") or "powershell").strip().lower()
    if shell not in {"powershell", "cmd", "sh", "bash"}:
        shell = "powershell"

    bindings: List[ParameterBinding] = [
        ParameterBinding(
            param_name="command_template",
            source=ParameterSourceEnum.SOP_CONSTANT,
            source_key="command_template",
            static_value=cmd,
        ),
        ParameterBinding(
            param_name="shell",
            source=ParameterSourceEnum.SOP_CONSTANT,
            source_key="shell",
            static_value=shell,
        ),
    ]

    if "{{entities.hostname}}" in cmd or "hostname" in required_entities:
        bindings.append(
            ParameterBinding(
                param_name="target_host",
                source=ParameterSourceEnum.TICKET_ENTITY,
                source_key="hostname",
            )
        )

    bindings.extend(_extract_placeholder_bindings(cmd, prefix="resolved_params"))
    return "shell_exec", operation, bindings


def _compile_tool_call_step(raw_step: Dict[str, Any]) -> Tuple[str, str, List[ParameterBinding]]:
    platform = str(raw_step.get("tool") or raw_step.get("platform") or "").strip().lower()
    func = str(raw_step.get("op") or raw_step.get("function_name") or "").strip().lower()
    comm_inputs = raw_step.get("comm_inputs") or raw_step.get("params") or {}

    if not platform or not func:
        raise MarkdownSOPCompileError("Tool call step is missing 'platform'/'function_name'")

    if (platform, func) in ADAPTER_SCHEMAS:
        bindings = [_binding_for_value(k, v) for k, v in comm_inputs.items()]
        return platform, func, bindings

    is_ro = func.startswith(_READONLY_FUNCTION_PREFIXES)
    op = "invoke_readonly" if is_ro else "invoke_mutating"
    bindings = [
        ParameterBinding(
            param_name="platform",
            source=ParameterSourceEnum.SOP_CONSTANT,
            source_key="platform",
            static_value=platform,
        ),
        ParameterBinding(
            param_name="function_name",
            source=ParameterSourceEnum.SOP_CONSTANT,
            source_key="function_name",
            static_value=func,
        ),
    ]
    for key, val in comm_inputs.items():
        bindings.append(_binding_for_value(f"inputs.{key}", val))
    return "external_tool", op, bindings


def compile_markdown_sop(
    filepath: str,
    *,
    tenant_id: str = "tenant-northwind",
    process_owner_approver: str,
    security_reviewer_approver: str,
) -> CompiledMarkdownSOP:
    """Compile one Ingestion Pipeline .md + YAML file into Hub JSON + StepBindings (dev only)."""
    require_dev("Markdown SOP loading")
    owner = str(process_owner_approver or "").strip()
    reviewer = str(security_reviewer_approver or "").strip()
    if len(owner) < 3 or len(reviewer) < 3:
        raise MarkdownSOPCompileError("Both a process owner approver and a security reviewer approver are required")
    if owner == reviewer:
        raise MarkdownSOPCompileError(
            "Two-person approval rule requires distinct process_owner and security_reviewer"
        )

    post = frontmatter.load(filepath)
    fm = dict(post.metadata or {})
    if not fm:
        raise MarkdownSOPCompileError(f"No YAML frontmatter found in '{filepath}'")

    if fm.get("is_executable") is False:
        reason = fm.get("unexecutable_reason") or "Marked is_executable=false"
        raise MarkdownSOPCompileError(f"Playbook is not executable: {reason}")

    sop_id = str(fm.get("sop_id") or "").strip()
    if not re.match(SOP_ID_PATTERN, sop_id):
        raise MarkdownSOPCompileError(f"Invalid ingestion sop_id '{sop_id}'")

    version = _normalize_sem_ver(fm.get("version"))
    title = escape_prompt_delimiters(str(fm.get("title") or sop_id).strip())
    description = (
        escape_prompt_delimiters(str(fm["description"]).strip())
        if fm.get("description")
        else None
    )
    classification = _parse_classification(fm.get("classification"))
    trigger_words = [
        escape_prompt_delimiters(str(w).strip())
        for w in (fm.get("trigger_words") or [])
        if str(w).strip()
    ]
    required_entities = [
        str(e).strip() for e in (fm.get("required_entities") or []) if str(e).strip()
    ]
    category = str(fm.get("category") or "").strip() or None

    raw_steps = fm.get("steps") or []
    if not isinstance(raw_steps, list) or not raw_steps:
        raise MarkdownSOPCompileError(f"Playbook '{sop_id}' has no executable steps")

    if fm.get("process_owner_approver") or fm.get("security_reviewer_approver"):
        logger.warning("Ignoring approvers named inside playbook '%s': a file cannot approve itself", sop_id)

    compiled_steps: List[Dict[str, Any]] = []
    step_bindings: List[StepBinding] = []

    for idx, raw_step in enumerate(raw_steps, start=1):
        step_num = int(raw_step.get("step_number") or raw_step.get("step") or idx)
        step_type = str(raw_step.get("step_type") or ("command" if raw_step.get("command") else "tool_call")).strip().lower()
        step_title = escape_prompt_delimiters(
            str(raw_step.get("sop_step_description") or raw_step.get("title") or f"Step {step_num}").strip()
        )[:160]

        if raw_step.get("tool") and raw_step.get("op"):
            tool_name = str(raw_step["tool"]).strip().lower()
            operation = str(raw_step["op"]).strip().lower()
            bindings = [
                _binding_for_value(k, v)
                for k, v in (raw_step.get("params") or {}).items()
            ]
        elif step_type == "command" or (raw_step.get("command") and step_type != "tool_call"):
            tool_name, operation, bindings = _compile_command_step(raw_step, required_entities)
        else:
            tool_name, operation, bindings = _compile_tool_call_step(raw_step)

        execute_if = raw_step.get("execute_if")
        if execute_if is not None:
            execute_if = str(execute_if).strip() or None

        parse_inst = raw_step.get("parse_instruction") or raw_step.get("output_parse_instruction")
        if parse_inst is not None:
            parse_inst = escape_prompt_delimiters(str(parse_inst).strip()) or None

        timeout_raw = int(raw_step.get("timeout_seconds") or 30)
        timeout_clamped = max(1, min(300, timeout_raw))

        compiled_steps.append(
            {
                "step": step_num,
                "title": step_title,
                "tool": tool_name,
                "op": operation,
                "step_type": step_type,
                "execute_if": execute_if,
                "parse_instruction": parse_inst,
                "timeout_seconds": timeout_clamped,
            }
        )

        step_bindings.append(
            StepBinding(
                sop_id=sop_id,
                sop_version=version,
                step_number=step_num,
                tool_name=tool_name,
                operation=operation,
                parameter_bindings=bindings,
                process_owner_approver=owner,
                security_reviewer_approver=reviewer,
                binding_hash=compute_binding_hash(
                    sop_id=sop_id,
                    sop_version=version,
                    step_number=step_num,
                    tool_name=tool_name,
                    operation=operation,
                    parameter_bindings=bindings,
                    process_owner_approver=owner,
                    security_reviewer_approver=reviewer,
                ),
            )
        )

    body_json = {
        "sop_id": sop_id,
        "version": version,
        "title": title,
        "description": description,
        "category": category,
        "target_os": fm.get("target_os", "windows"),
        "trigger_words": trigger_words,
        "required_entities": required_entities,
        "source_format": "markdown_yaml",
        "steps": compiled_steps,
    }

    return CompiledMarkdownSOP(
        sop_id=sop_id,
        version=version,
        title=title,
        classification=classification,
        tenant_id=tenant_id,
        description=description,
        trigger_words=trigger_words,
        required_entities=required_entities,
        category=category,
        body_json=body_json,
        step_bindings=step_bindings,
        source_path=str(filepath),
    )


def load_markdown_directory(
    directory: str,
    *,
    tenant_id: str = "tenant-northwind",
    process_owner_approver: str,
    security_reviewer_approver: str,
) -> Tuple[List[CompiledMarkdownSOP], List[Dict[str, str]]]:
    """Load all .md SOP playbooks from a directory recursively, returning (compiled, rejected). Dev only."""
    require_dev("Markdown SOP loading")
    root = Path(directory)
    if not root.exists():
        return [], []

    compiled: List[CompiledMarkdownSOP] = []
    rejected: List[Dict[str, str]] = []
    for md_path in sorted(root.rglob("*.md")):
        if md_path.name.lower() == "index.md":
            continue
        try:
            compiled.append(compile_markdown_sop(
                str(md_path), tenant_id=tenant_id,
                process_owner_approver=process_owner_approver,
                security_reviewer_approver=security_reviewer_approver,
            ))
        except Exception as exc:
            rejected.append({"path": str(md_path), "reason": str(exc)})
    return compiled, rejected
