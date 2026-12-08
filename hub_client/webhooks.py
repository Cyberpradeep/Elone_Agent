"""Signed Governance Hub Webhook Receiver & Replay Guard (Work Plan Pages 6-7, Rule 6).

Verifies Ed25519 signatures on sop.deactivated, sop.superseded, and
sop.version_published events, enforces a 5-minute (300s) replay window,
invalidates Chezhian's caches via CacheInvalidator, and marks active SOP runs
to halt before their next state-changing step.
"""

from datetime import datetime, timezone
import threading
from typing import Any, Callable, Dict, Optional, Set
from pydantic import BaseModel, ConfigDict, Field

from contracts.sop import SOP_ID_PATTERN
from hub_client.crypto import CryptographicVerificationError, verify_canonical_signature_or_raise

SUPPORTED_WEBHOOK_EVENTS: Set[str] = {
    "sop.deactivated",
    "sop.superseded",
    "sop.version_published",
}


class WebhookVerificationError(Exception):
    """Raised when a Hub webhook fails signature, freshness, or schema checks."""

    pass


class HubWebhookEvent(BaseModel):
    """Schema for incoming signed Governance Hub lifecycle webhook events."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(..., min_length=4)
    event_type: str
    tenant_id: str = Field(..., min_length=3, max_length=64)
    sop_id: str = Field(..., pattern=SOP_ID_PATTERN)
    sop_version: Optional[str] = None
    sent_at: datetime
    signature: str = Field(..., min_length=64)
    key_id: Optional[str] = None


def _to_naive_utc(dt: datetime) -> datetime:
    """Normalize aware or naive datetime to naive UTC for consistent comparison."""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class HubWebhookReceiver:
    """Fail-closed receiver for signed Governance Hub lifecycle events."""

    def __init__(
        self,
        hub_public_key: str,
        cache_invalidator: Optional[Any] = None,
        run_halt_callback: Optional[Callable[[str, str, str], None]] = None,
        max_age_seconds: int = 300,
    ) -> None:
        self.hub_public_key = hub_public_key
        self.cache_invalidator = cache_invalidator
        self.run_halt_callback = run_halt_callback
        self.max_age_seconds = max_age_seconds
        self._seen_events: Set[str] = set()
        self._halted_sops: Dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def verify_and_handle(
        self,
        payload: Dict[str, Any],
        current_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Validate schema, timestamp freshness (<=5m), and Ed25519 signature."""
        try:
            event = HubWebhookEvent.model_validate(payload)
        except Exception as exc:
            raise WebhookVerificationError(f"INVALID_WEBHOOK_PAYLOAD: {exc}") from exc

        if event.event_type not in SUPPORTED_WEBHOOK_EVENTS:
            raise WebhookVerificationError(f"UNSUPPORTED_WEBHOOK_EVENT: '{event.event_type}'")

        now = _to_naive_utc(current_time or datetime.utcnow())
        sent_at = _to_naive_utc(event.sent_at)
        age_seconds = (now - sent_at).total_seconds()

        # Rule 6: reject events older than 5 minutes (or >60s future-dated)
        if age_seconds > self.max_age_seconds or age_seconds < -60:
            raise WebhookVerificationError(
                f"STALE_OR_INVALID_WEBHOOK_TIMESTAMP: event age {age_seconds:.1f}s outside [ -60, {self.max_age_seconds} ]s"
            )

        signed_body = {
            "event_id": event.event_id,
            "event_type": event.event_type,
            "tenant_id": event.tenant_id,
            "sop_id": event.sop_id,
            "sop_version": event.sop_version,
            "sent_at": event.sent_at.isoformat(),
        }
        try:
            verify_canonical_signature_or_raise(
                self.hub_public_key,
                event.signature,
                signed_body,
                context=f"HubWebhook {event.event_id}",
            )
        except CryptographicVerificationError as exc:
            raise WebhookVerificationError(str(exc)) from exc

        with self._lock:
            if event.event_id in self._seen_events:
                raise WebhookVerificationError(f"DUPLICATE_WEBHOOK_REPLAY: '{event.event_id}'")
            self._seen_events.add(event.event_id)
            if event.event_type in ("sop.deactivated", "sop.superseded"):
                self._halted_sops[(event.tenant_id, event.sop_id)] = event.event_type

        invalidated = 0
        if self.cache_invalidator is not None:
            invalidated = self.cache_invalidator.on_hub_webhook(
                event.tenant_id,
                event.event_type,
                event.sop_id,
            )

        if self.run_halt_callback is not None and event.event_type in ("sop.deactivated", "sop.superseded"):
            self.run_halt_callback(event.tenant_id, event.sop_id, event.event_type)

        return {
            "event_id": event.event_id,
            "event_type": event.event_type,
            "tenant_id": event.tenant_id,
            "sop_id": event.sop_id,
            "cache_entries_invalidated": invalidated,
            "run_halt_flagged": event.event_type in ("sop.deactivated", "sop.superseded"),
        }

    def is_sop_halted(self, tenant_id: str, sop_id: str) -> Optional[str]:
        """Return halt reason if a deactivation/superseded webhook flagged this SOP."""
        with self._lock:
            return self._halted_sops.get((tenant_id, sop_id))
