"""Runtime parameter substitution and variable state extraction for Ingestion .md SOPs."""

import re
from typing import Any, Dict, Optional

from contracts.plan import ExecutionStep

_STEP_VAR_RE = re.compile(r"^\$\{steps\.([A-Za-z0-9_.-]+)\}$")
_EXTRACT_RE = re.compile(
    r"extract\s+response\.([A-Za-z0-9_.-]+)\s+to\s+variables\.([A-Za-z0-9_.-]+)",
    flags=re.IGNORECASE,
)
_IF_ELSE_RE = re.compile(
    r"if\s+(.+?),\s*set\s+variables\.([A-Za-z0-9_.-]+)\s*=\s*([A-Za-z0-9_.'\"-]+)"
    r"(?:.*?\belse\s+set\s+variables\.([A-Za-z0-9_.-]+)\s*=\s*([A-Za-z0-9_.'\"-]+))?",
    flags=re.IGNORECASE,
)


def _coerce_literal(raw: str) -> Any:
    val = raw.strip().strip("'\"")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    if val.isdigit():
        return int(val)
    return val


def _lookup_dotted(data: Dict[str, Any], path: str) -> Any:
    cur: Any = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _resolve_value(val: Any, variables: Dict[str, Any]) -> Any:
    if isinstance(val, dict):
        return {k: _resolve_value(v, variables) for k, v in val.items()}
    if isinstance(val, list):
        return [_resolve_value(v, variables) for v in val]
    if isinstance(val, str):
        match = _STEP_VAR_RE.match(val.strip())
        if match:
            key = match.group(1)
            resolved = _lookup_dotted(variables, key)
            if resolved is None:
                raise ValueError(
                    f"Runtime variable '{key}' required by placeholder '{val}' is not set"
                )
            return resolved
    return val


def resolve_runtime_step_parameters(
    step: ExecutionStep,
    variables: Dict[str, Any],
) -> ExecutionStep:
    """Resolve ${steps.<var>} placeholders in step.parameters from accumulated runtime variables."""
    resolved_params = _resolve_value(step.parameters, variables)
    if resolved_params == step.parameters:
        return step
    return step.model_copy(update={"parameters": resolved_params})


def _eval_parse_condition(cond_text: str, output: Dict[str, Any]) -> bool:
    cond = cond_text.strip()
    parsed = output.get("parsed_fields") if isinstance(output.get("parsed_fields"), dict) else {}
    merged: Dict[str, Any] = {**output, **parsed}
    stdout = str(output.get("stdout") or "")
    exit_code = output.get("exit_code")

    resp_cmp = re.match(
        r"^response\.([A-Za-z0-9_.-]+)\s*(==|!=)\s*(['\"]?[^'\"]+['\"]?)$",
        cond,
        flags=re.IGNORECASE,
    )
    if resp_cmp:
        field_name, op, expected_raw = resp_cmp.groups()
        actual = _lookup_dotted(merged, field_name)
        expected = _coerce_literal(expected_raw)
        if isinstance(actual, str) and isinstance(expected, str):
            eq = actual.lower() == expected.lower()
        else:
            eq = actual == expected
        return eq if op == "==" else not eq

    low = cond.lower()
    if "exit code is 0" in low or "ping replies are received" in low or "all responses are successful" in low:
        return exit_code == 0 if exit_code is not None else True
    if "tracert fails" in low:
        return exit_code is not None and exit_code != 0
    svc_match = re.search(r"service status is ['\"]?([a-z0-9_-]+)['\"]?", low)
    if svc_match:
        target_status = svc_match.group(1).lower()
        actual_status = str(merged.get("status") or "").lower()
        return actual_status == target_status or f"status: {target_status}" in stdout.lower()
    if "any events found" in low:
        return (exit_code in (0, None)) and bool(stdout.strip()) and "no events" not in stdout.lower()
    code_match = re.search(r"response code is (\d{3})", low)
    if code_match:
        expected_code = code_match.group(1)
        return str(merged.get("http_code") or "") == expected_code or expected_code in stdout
    return exit_code in (0, None)


def extract_variables_from_instruction(
    parse_instruction: Optional[str],
    output: Optional[Dict[str, Any]],
    variables: Dict[str, Any],
) -> Dict[str, Any]:
    """Deterministically apply Ingestion parse_instruction rules onto runtime variables."""
    if not output:
        return variables
    updated = dict(variables)
    parsed = output.get("parsed_fields") if isinstance(output.get("parsed_fields"), dict) else {}
    merged = {**output, **parsed}

    if not parse_instruction:
        return updated

    for src_field, target_var in _EXTRACT_RE.findall(parse_instruction):
        val = _lookup_dotted(merged, src_field)
        if val is not None:
            updated[target_var] = val

    if_match = _IF_ELSE_RE.search(parse_instruction)
    if if_match:
        cond_text, true_var, true_raw, else_var, else_raw = if_match.groups()
        if _eval_parse_condition(cond_text, output):
            updated[true_var] = _coerce_literal(true_raw)
        elif else_var and else_raw is not None:
            updated[else_var] = _coerce_literal(else_raw)

    return updated
