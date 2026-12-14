"""Map a verified Hub canonical SOP plus its approved binding file to the planner's step list.

The planner (DeterministicPlanner) reads body_json["steps"] in the md_loader format:
{"step", "title", "tool", "op", "step_type", "execute_if", "parse_instruction", "timeout_seconds"}.
Hub steps are plain language ({"n", "action", "input", ...}) and name no tool, so this
adapter builds that list:

- title comes from the Hub step's "action" (untrusted text: shown to people, never run);
- tool/op come from the approved binding file only, never from the SOP text;
- a manual step becomes a hand-over step that stops the run with NEEDS_HUMAN.

The Hub SOP's signature and hash are checked by HubClient before this runs. The returned
payload keeps the Hub's canonical_sha256 and signature fields so the pre-step guard still
compares against the Hub; its body_json is the derived step list, not the signed body.
"""

from typing import Any, Dict, List

from agents.a2_planning.binding_files import BindingFile, BindingRefusedError, ManualStep, hub_step_numbers
from contracts.plan import HUMAN_HANDOVER_OPERATION, HUMAN_HANDOVER_TOOL, MANUAL_STEP_TYPE
from contracts.sop import SignedSOPPayload

TOOL_STEP_TYPE = "tool_call"
DEFAULT_STEP_TIMEOUT_SECONDS = 30
_MAX_TITLE_CHARS = 200


def _title_for(raw_step: Dict[str, Any], n: int) -> str:
    """Plain-language title from the Hub's "action"; collapsed to one line and capped."""
    action = raw_step.get("action")
    text = " ".join(str(action).split()) if isinstance(action, str) else ""
    if len(text) < 3:
        return f"Step {n}"
    return text[:_MAX_TITLE_CHARS]


def build_planner_steps(sop: SignedSOPPayload, binding_file: BindingFile) -> List[Dict[str, Any]]:
    """Build the planner's step list in Hub step order, one entry per Hub step."""
    numbers = hub_step_numbers(sop)
    entries = {entry.step: entry for entry in binding_file.steps}
    raw_by_n = {raw["n"]: raw for raw in sop.body_json["steps"]}
    steps: List[Dict[str, Any]] = []
    for n in numbers:
        entry = entries.get(n)
        if entry is None:
            raise BindingRefusedError(f"{sop.sop.sop_id} step {n} has no entry in the binding file")
        manual = isinstance(entry, ManualStep)
        steps.append({
            "step": n,
            "title": _title_for(raw_by_n[n], n),
            "tool": HUMAN_HANDOVER_TOOL if manual else entry.tool,
            "op": HUMAN_HANDOVER_OPERATION if manual else entry.op,
            "step_type": MANUAL_STEP_TYPE if manual else TOOL_STEP_TYPE,
            "execute_if": None,
            "parse_instruction": None,
            "timeout_seconds": DEFAULT_STEP_TIMEOUT_SECONDS,
        })
    return steps


def to_plannable_sop(sop: SignedSOPPayload, binding_file: BindingFile) -> SignedSOPPayload:
    """Return the payload the planner reads: same SOP reference and hash, mapped steps."""
    body = {
        "steps": build_planner_steps(sop, binding_file),
        "mapped_from": "hub_api_v1",
        "binding_approved_at": binding_file.approved_at.isoformat(),
    }
    return sop.model_copy(update={"body_json": body})
