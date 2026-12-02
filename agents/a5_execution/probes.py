"""State Probes (A5).

A probe is a read-only check that tells the executor whether a change is
already in effect. It is used twice:

1. Before a change: if the target is already in the desired state, the step
   is skipped (edge case 8, INC-2042).
2. After an unknown outcome (timeout) or a failure: if the change did take
   effect, the step counts as done and is not repeated (INC-2041). If it did
   not, a retry is safe.

A state-changing operation with no probe and no idempotency guarantee is never
retried after an unknown outcome; it goes to a human instead.
"""

from dataclasses import dataclass
from typing import Any, Callable, Dict, Tuple


@dataclass(frozen=True)
class StateProbe:
    read_tool: str
    read_operation: str
    params: Callable[[Dict[str, Any]], Dict[str, Any]]
    is_desired: Callable[[Dict[str, Any]], bool]
    description: str
    skip_if_already_desired: bool = True


DEFAULT_PROBES: Dict[Tuple[str, str], StateProbe] = {
    ("winrm_jea", "restart_service"): StateProbe(
        read_tool="winrm_jea",
        read_operation="get_service",
        params=lambda p: {"name": p["name"], "target_host": p["target_host"]},
        is_desired=lambda out: out.get("status") == "RUNNING",
        description="service is running",
    ),
}
