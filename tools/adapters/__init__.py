"""Tool adapters: the only code that touches target systems."""

from tools.adapters.base import (
    Adapter,
    AdapterError,
    AdapterResult,
    RawReply,
    cap_payload,
    invoke_adapter,
)
from tools.adapters.redaction import redact_payload, redact_text

__all__ = [
    "Adapter",
    "AdapterError",
    "AdapterResult",
    "RawReply",
    "cap_payload",
    "invoke_adapter",
    "redact_payload",
    "redact_text",
]
