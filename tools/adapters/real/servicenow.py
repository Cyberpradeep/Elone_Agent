"""Real ServiceNow Adapter (B3, ServiceNow developer instance).

Uses the REST Table API over HTTPS. Only the fields the output schemas need
are requested (sysparm_fields), so replies stay small. Incident numbers are
validated by the input schema before they reach an encoded query, so they
cannot add query clauses.
"""

import logging
from typing import Any, Dict, Optional

import httpx

from contracts.adapters import AddWorkNoteInput, GetIncidentInput
from tools.adapters.base import Adapter, AdapterError, AdapterTimeout, RawReply
from tools.adapters.real.config import ServiceNowConfig
from tools.credentials.broker import CredentialKindEnum, StepCredential
from tools.registry.specs import SERVICENOW

logger = logging.getLogger(__name__)

INCIDENT_TABLE = "/api/now/table/incident"
INCIDENT_FIELDS = "sys_id,number,state,short_description,assignment_group"


class ServiceNowAdapter(Adapter):
    """Incident read and work notes on a ServiceNow developer instance."""

    requires_credential = True

    def __init__(self, config: ServiceNowConfig, transport: Optional[httpx.BaseTransport] = None):
        super().__init__(SERVICENOW)
        self.config = config
        self._transport = transport

    def health_check(self) -> bool:
        return bool(self.config.instance_url)

    def call(self, operation: str, request: Any, credential: Optional[StepCredential] = None) -> RawReply:
        if credential is None:
            raise AdapterError("CREDENTIAL_MISSING", "ServiceNow calls need a per-step credential")
        handler = getattr(self, f"_op_{operation}", None)
        if handler is None:
            raise AdapterError("OPERATION_NOT_IMPLEMENTED", f"servicenow has no handler for '{operation}'")
        with self._client(credential, self.spec.timeout_for(operation)) as client:
            return handler(client, request)

    def _client(self, credential: StepCredential, timeout: int) -> httpx.Client:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        auth = None
        if credential.kind == CredentialKindEnum.TOKEN:
            headers["Authorization"] = f"Bearer {credential.secret.get_secret_value()}"
        else:
            auth = httpx.BasicAuth(credential.username or "", credential.secret.get_secret_value())
        return httpx.Client(
            base_url=self.config.instance_url,
            timeout=timeout,
            verify=self.config.ca_cert or True,
            headers=headers,
            auth=auth,
            transport=self._transport,
            follow_redirects=False,
        )

    def _request(self, client: httpx.Client, method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise AdapterTimeout("UPSTREAM_TIMEOUT", f"ServiceNow {method} timed out") from e
        except httpx.TransportError as e:
            raise AdapterError("SERVICENOW_UNREACHABLE", f"Cannot reach ServiceNow ({type(e).__name__})") from e

        status = response.status_code
        if status == 401:
            raise AdapterError("AUTH_FAILED", "ServiceNow rejected the credential")
        if status == 403:
            raise AdapterError("ACCESS_DENIED", "ServiceNow user lacks the required role")
        if status == 404:
            raise AdapterError("INCIDENT_NOT_FOUND", "ServiceNow record not found")
        if status == 429:
            raise AdapterError("RATE_LIMITED", "ServiceNow rate limit reached")
        if status >= 500:
            raise AdapterError("SERVICENOW_UNAVAILABLE", f"ServiceNow returned HTTP {status}")
        if status >= 400:
            raise AdapterError("SERVICENOW_ERROR", f"ServiceNow returned HTTP {status}")
        try:
            body = response.json()
        except ValueError as e:
            raise AdapterError("SERVICENOW_ERROR", "ServiceNow returned a non-JSON body") from e
        if not isinstance(body, dict) or "result" not in body:
            raise AdapterError("SERVICENOW_ERROR", "ServiceNow reply has no 'result'")
        return body

    def _find_incident(self, client: httpx.Client, number: str) -> Dict[str, Any]:
        body = self._request(
            client,
            "GET",
            INCIDENT_TABLE,
            params={
                "sysparm_query": f"number={number}",
                "sysparm_limit": "1",
                "sysparm_fields": INCIDENT_FIELDS,
                "sysparm_display_value": "true",
                "sysparm_exclude_reference_link": "true",
            },
        )
        records = body["result"]
        if not records:
            raise AdapterError("INCIDENT_NOT_FOUND", f"Incident '{number}' does not exist")
        return records[0]

    def _op_get_incident(self, client: httpx.Client, req: GetIncidentInput) -> RawReply:
        record = self._find_incident(client, req.incident_number)
        output = {
            "incident_number": record.get("number") or req.incident_number,
            "state": str(record.get("state") or "Unknown")[:40],
            "short_description": str(record.get("short_description") or "")[:160],
            "assignment_group": (str(record["assignment_group"])[:100] if record.get("assignment_group") else None),
        }
        return RawReply(output=output, raw={"table": "incident", "record": record})

    def _op_add_work_note(self, client: httpx.Client, req: AddWorkNoteInput) -> RawReply:
        record = self._find_incident(client, req.incident_number)
        sys_id = record.get("sys_id")
        if not sys_id:
            raise AdapterError("SERVICENOW_ERROR", "Incident record has no sys_id")
        body = self._request(
            client,
            "PATCH",
            f"{INCIDENT_TABLE}/{sys_id}",
            params={"sysparm_fields": "sys_id,number,sys_mod_count"},
            json={"work_notes": req.note},
        )
        updated = body["result"]
        note_id = f"{sys_id}-{updated.get('sys_mod_count', '0')}"
        return RawReply(
            output={"incident_number": req.incident_number, "note_id": note_id},
            raw={"table": "incident", "sys_id": sys_id, "sys_mod_count": updated.get("sys_mod_count")},
        )
