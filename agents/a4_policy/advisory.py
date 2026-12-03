"""Safe Optional LLM Policy Advisory Wrapper & Circuit Breaker (EC-10 & EC-37).

Provides:
- Strict JSON validation on LLM advisory responses; invalid JSON falls back cleanly (EC-10).
- Circuit breaker on external LLM provider 500/503 outages (EC-37).
- Preserves Rule 3: advisory risks may only raise deterministic code risk, never lower it.
"""

import json
import logging
import threading
import time
from typing import Callable, Dict, Optional
from pydantic import BaseModel, ConfigDict, Field

from contracts.policy import RiskLevelEnum
from contracts.plan import ExecutionPlan

logger = logging.getLogger(__name__)


class AdvisoryResponsePayload(BaseModel):
    """Expected JSON contract from an optional policy advisory LLM."""

    model_config = ConfigDict(extra="forbid")

    step_risks: Dict[str, int] = Field(default_factory=dict)
    rationale: Optional[str] = None


class AdvisoryResult(BaseModel):
    """Normalized advisory lookup outcome with fallback telemetry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    advisories: Dict[int, RiskLevelEnum] = Field(default_factory=dict)
    used_fallback: bool = False
    fallback_reason: Optional[str] = None
    circuit_open: bool = False


class LLMAdvisoryCircuitBreaker:
    """Thread-safe circuit breaker tripping after repeated LLM provider errors."""

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._lock = threading.Lock()

    def is_open(self) -> bool:
        """Return True if circuit is open and cooldown window has not elapsed."""
        with self._lock:
            if self._opened_at is None:
                return False
            if (self._clock() - self._opened_at) >= self.cooldown_seconds:
                self._opened_at = None
                self._consecutive_failures = 0
                return False
            return True

    def record_success(self) -> None:
        """Reset failure counters after a healthy provider response."""
        with self._lock:
            self._consecutive_failures = 0
            self._opened_at = None

    def record_failure(self) -> bool:
        """Increment failure count; return True if circuit just tripped open."""
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.failure_threshold:
                self._opened_at = self._clock()
                return True
            return False


def parse_llm_advisory_json(raw_text: str) -> Dict[int, RiskLevelEnum]:
    """Strictly parse advisory JSON or raise ValueError on malformed/non-JSON output."""
    if not raw_text or not raw_text.strip():
        raise ValueError("Empty advisory JSON output")

    data = json.loads(raw_text)
    parsed = AdvisoryResponsePayload.model_validate(data)
    result: Dict[int, RiskLevelEnum] = {}
    for step_key, raw_level in parsed.step_risks.items():
        step_num = int(step_key)
        result[step_num] = RiskLevelEnum(int(raw_level))
    return result


class SafeLLMAdvisoryClient:
    """Failsafe wrapper invoking an optional recorded/live LLM advisory provider."""

    def __init__(
        self,
        provider: Optional[Callable[[ExecutionPlan], str]] = None,
        circuit_breaker: Optional[LLMAdvisoryCircuitBreaker] = None,
    ) -> None:
        self.provider = provider
        self.circuit_breaker = circuit_breaker or LLMAdvisoryCircuitBreaker()

    def get_advisories(self, plan: ExecutionPlan) -> AdvisoryResult:
        """Fetch and validate step risk advisories, falling back deterministically on errors."""
        if self.provider is None:
            return AdvisoryResult(advisories={}, used_fallback=True, fallback_reason="NO_PROVIDER_CONFIGURED")

        if self.circuit_breaker.is_open():
            return AdvisoryResult(
                advisories={},
                used_fallback=True,
                fallback_reason="CIRCUIT_BREAKER_OPEN",
                circuit_open=True,
            )

        try:
            raw_output = self.provider(plan)
            advisories = parse_llm_advisory_json(raw_output)
            self.circuit_breaker.record_success()
            return AdvisoryResult(advisories=advisories, used_fallback=False, circuit_open=False)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("LLM advisory returned invalid JSON; using deterministic policy fallback: %s", exc)
            return AdvisoryResult(
                advisories={},
                used_fallback=True,
                fallback_reason=f"INVALID_LLM_JSON: {exc}",
                circuit_open=False,
            )
        except Exception as exc:
            tripped = self.circuit_breaker.record_failure()
            logger.warning("LLM advisory provider failure (%s); deterministic fallback active.", exc)
            return AdvisoryResult(
                advisories={},
                used_fallback=True,
                fallback_reason=f"LLM_PROVIDER_DOWN: {exc}",
                circuit_open=tripped or self.circuit_breaker.is_open(),
            )
