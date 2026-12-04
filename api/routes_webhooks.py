"""Signed Governance Hub Webhook API Route (Rule 6, PR-18)."""

import threading
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException

from hub_client.webhooks import HubWebhookReceiver, WebhookVerificationError

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
_HOOK_LOCK = threading.Lock()
_RECEIVER: Optional[HubWebhookReceiver] = None


def configure_webhook_receiver(receiver: Optional[HubWebhookReceiver]) -> None:
    """Bind or clear the signed HubWebhookReceiver used by /api/v1/webhooks/hub."""
    global _RECEIVER
    with _HOOK_LOCK:
        _RECEIVER = receiver


def get_webhook_receiver() -> HubWebhookReceiver:
    if _RECEIVER is None:
        raise HTTPException(status_code=503, detail="WEBHOOK_RECEIVER_NOT_CONFIGURED")
    return _RECEIVER


@router.post("/hub")
async def receive_hub_webhook(
    payload: Dict[str, Any],
    receiver: HubWebhookReceiver = Depends(get_webhook_receiver),
) -> Dict[str, Any]:
    try:
        return receiver.verify_and_handle(payload)
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
