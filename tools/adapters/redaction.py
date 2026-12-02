"""Secret Redaction for Adapter Inputs and Outputs (B2).

Two layers:
1. Keys: any dict key containing a redact field name (e.g. "password",
   "api_key") has its value replaced with REDACTED.
2. Text: secrets embedded in strings ("password=abc", "Bearer eyJ...",
   AWS access keys) are replaced in place.

Redaction returns a new structure; the input is never modified.
"""

import re
from typing import Any, Iterable, List, Tuple
from contracts.execution import REDACTED

SECRET_TEXT_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (
        re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|token)\b(\s*[:=]\s*)[^\s,;\"']+"),
        r"\1\2" + REDACTED,
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
]


def redact_text(text: str) -> str:
    """Replace secrets embedded in free text."""
    for pattern, replacement in SECRET_TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _is_secret_key(key: Any, fields: Iterable[str]) -> bool:
    lowered = str(key).lower()
    return any(field.lower() in lowered for field in fields)


def redact_payload(data: Any, fields: Iterable[str]) -> Any:
    """Return a copy of data with secret keys and embedded secrets redacted."""
    fields = list(fields)
    if isinstance(data, dict):
        return {
            key: (REDACTED if value is not None and _is_secret_key(key, fields) else redact_payload(value, fields))
            for key, value in data.items()
        }
    if isinstance(data, (list, tuple)):
        return [redact_payload(item, fields) for item in data]
    if isinstance(data, str):
        return redact_text(data)
    return data
