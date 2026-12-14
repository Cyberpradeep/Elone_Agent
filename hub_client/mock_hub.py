"""Standalone Offline Mock Governance Hub Service.

Simulates the versioned read-only /api/v1/exec endpoints of Elone_Agent.
Serves cryptographically signed synthetic pilot SOPs with fault injection controls
for testing fail-closed behavior, signature validation, and outage handling.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
import uuid
from contracts.canonical import compute_canonical_hash
from contracts.sop import (
    SOPClassificationEnum,
    SOPReference,
    SOPStatusEnum,
    SignedSOPPayload,
)
from hub_client.crypto import (
    generate_ed25519_keypair,
    sign_canonical_payload,
)
from shared.environment import require_dev


class HubConnectionError(Exception):
    """Raised when the Governance Hub is unreachable."""

    pass


class MockHubService:
    """In-memory Governance Hub test double serving signed pilot and ingestion .md SOPs."""

    def __init__(
        self,
        key_id: str = "hub-key-2026-v1",
        *,
        include_pilot_sops: bool = True,
    ):
        self.key_id = key_id
        self._private_key_hex, self._public_key_hex = generate_ed25519_keypair()
        self._outage_mode: bool = False
        self._tamper_mode: bool = False
        self._sops: Dict[str, Dict[str, Any]] = {}
        self._sop_bindings: Dict[str, List[Any]] = {}
        self._md_load_rejected: List[Dict[str, str]] = []
        self._sop_requests: List[Dict[str, Any]] = []
        if include_pilot_sops:
            self._init_pilot_sops()

    def _init_pilot_sops(self) -> None:
        """Seed the mock hub with the 4 pilot synthetic SOPs."""
        # 1. Print Spooler (SOP-WIN-014) - SUCCESS path
        self._register_sop(
            sop_id="SOP-WIN-014",
            version="1.0.0",
            title="Print Spooler Service Recovery Procedure",
            classification=SOPClassificationEnum.INTERNAL,
            tenant_id="tenant-northwind",
            steps=[
                {"step": 1, "title": "Query Spooler Status", "tool": "winrm_jea", "op": "get_service", "params": {"name": "Spooler"}},
                {"step": 2, "title": "Restart Spooler", "tool": "winrm_jea", "op": "restart_service", "params": {"name": "Spooler"}},
            ],
        )

        # 2. DNS Resolution Issue (SOP-NET-006) - SUCCESS path
        self._register_sop(
            sop_id="SOP-NET-006",
            version="1.0.0",
            title="DNS Resolution Remediation Procedure",
            classification=SOPClassificationEnum.INTERNAL,
            tenant_id="tenant-northwind",
            steps=[
                {"step": 1, "title": "Check Resolution", "tool": "winrm_jea", "op": "nslookup", "params": {"target": "gateway.local"}},
                {"step": 2, "title": "Flush DNS Cache", "tool": "winrm_jea", "op": "flush_dns", "params": {}},
            ],
        )

        # 3. SQL Server Down (SOP-DB-021) - NEEDS HUMAN INTERVENTION
        self._register_sop(
            sop_id="SOP-DB-021",
            version="1.0.0",
            title="SQL Production Database Recovery",
            classification=SOPClassificationEnum.RESTRICTED,
            tenant_id="tenant-northwind",
            steps=[
                {"step": 1, "title": "Check DB Status", "tool": "monitoring", "op": "check_sql", "params": {"instance": "PROD-SQL-01"}},
                {"step": 2, "title": "Restart DB Service", "tool": "winrm_jea", "op": "restart_service", "params": {"name": "MSSQLSERVER"}},
            ],
        )

        # 4. Backup Failed (SOP-BKP-003) - FAILED / RETRY EXHAUSTION
        self._register_sop(
            sop_id="SOP-BKP-003",
            version="1.0.0",
            title="Nightly Backup Job Recovery",
            classification=SOPClassificationEnum.CONFIDENTIAL,
            tenant_id="tenant-northwind",
            steps=[
                {"step": 1, "title": "Check Backup Agent", "tool": "backup_api", "op": "agent_health", "params": {}},
                {"step": 2, "title": "Trigger Backup Job", "tool": "backup_api", "op": "run_backup", "params": {"policy": "FullDaily"}},
            ],
        )

    def _register_sop(
        self,
        sop_id: str,
        version: str,
        title: str,
        classification: SOPClassificationEnum,
        tenant_id: str,
        steps: List[Dict[str, Any]],
        *,
        body_json_override: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        trigger_words: Optional[List[str]] = None,
        required_entities: Optional[List[str]] = None,
        category: Optional[str] = None,
        source_format: Optional[str] = None,
    ) -> None:
        body_json = body_json_override or {
            "sop_id": sop_id,
            "version": version,
            "title": title,
            "steps": steps,
        }
        canonical_sha256 = compute_canonical_hash(body_json)
        sig = sign_canonical_payload(self._private_key_hex, body_json)

        sop_ref = SOPReference(
            sop_id=sop_id,
            version=version,
            canonical_hash=canonical_sha256,
            title=title,
            classification=classification,
            tenant_id=tenant_id,
            description=description,
            trigger_words=trigger_words or [],
            required_entities=required_entities or [],
            category=category,
            source_format=source_format,
        )

        self._sops[sop_id] = {
            "ref": sop_ref,
            "body_json": body_json,
            "canonical_sha256": canonical_sha256,
            "signature": sig,
            "status": SOPStatusEnum.PUBLISHED,
        }

    def _register_compiled_md(
        self,
        compiled: Any,
        binding_registry: Optional[Any] = None,
    ) -> List[Any]:
        self._register_sop(
            sop_id=compiled.sop_id,
            version=compiled.version,
            title=compiled.title,
            classification=compiled.classification,
            tenant_id=compiled.tenant_id,
            steps=compiled.body_json["steps"],
            body_json_override=compiled.body_json,
            description=compiled.description,
            trigger_words=compiled.trigger_words,
            required_entities=compiled.required_entities,
            category=compiled.category,
            source_format="markdown_yaml",
        )
        bindings = list(compiled.step_bindings)
        self._sop_bindings[compiled.sop_id] = bindings
        if binding_registry is not None:
            for binding in bindings:
                binding_registry.register(binding, dev_only=True)
        return bindings

    def load_markdown_file(
        self,
        filepath: str,
        *,
        tenant_id: str = "tenant-northwind",
        binding_registry: Optional[Any] = None,
        process_owner_approver: str,
        security_reviewer_approver: str,
    ) -> List[Any]:
        """Compile, Ed25519-sign, and publish a single Ingestion .md SOP file. Dev only."""
        from hub_client.md_loader import compile_markdown_sop

        require_dev("Markdown SOP loading (MockHubService)")
        compiled = compile_markdown_sop(
            filepath, tenant_id=tenant_id,
            process_owner_approver=process_owner_approver,
            security_reviewer_approver=security_reviewer_approver,
        )
        return self._register_compiled_md(compiled, binding_registry=binding_registry)

    def load_markdown_directory(
        self,
        directory: str,
        *,
        tenant_id: str = "tenant-northwind",
        binding_registry: Optional[Any] = None,
        process_owner_approver: str,
        security_reviewer_approver: str,
    ) -> Dict[str, Any]:
        """Compile, sign, and register all valid Ingestion .md SOPs under a directory. Dev only.

        The caller names the two approvers; nothing is defaulted or read from the files.
        """
        from hub_client.md_loader import load_markdown_directory as _load_dir

        require_dev("Markdown SOP loading (MockHubService)")
        compiled_list, rejected = _load_dir(
            directory, tenant_id=tenant_id,
            process_owner_approver=process_owner_approver,
            security_reviewer_approver=security_reviewer_approver,
        )
        loaded_ids: List[str] = []
        for compiled in compiled_list:
            self._register_compiled_md(compiled, binding_registry=binding_registry)
            loaded_ids.append(compiled.sop_id)
        self._md_load_rejected.extend(rejected)
        return {"loaded": loaded_ids, "rejected": rejected}

    def register_all_bindings(self, binding_registry: Any) -> int:
        """Register all compiled StepBindings for Hub-loaded .md SOPs into a BindingRegistry (as dev-only)."""
        count = 0
        for bindings in self._sop_bindings.values():
            for binding in bindings:
                binding_registry.register(binding, dev_only=True)
                count += 1
        return count

    # --- Fault Injection Controls ---

    def set_outage(self, active: bool) -> None:
        """Simulate complete Governance Hub network downtime."""
        self._outage_mode = active

    def set_tamper_signature(self, active: bool) -> None:
        """Simulate signature tampering or cryptographic corruption."""
        self._tamper_mode = active

    def deactivate_sop(self, sop_id: str) -> None:
        """Simulate dynamic SOP deactivation."""
        if sop_id in self._sops:
            self._sops[sop_id]["status"] = SOPStatusEnum.DEACTIVATED

    # --- Public API Endpoints (/api/v1/exec) ---

    def get_signing_keys(self) -> Dict[str, Any]:
        """GET /api/v1/exec/signing-keys"""
        if self._outage_mode:
            raise HubConnectionError("Hub service unreachable (HTTP 503)")
        return {
            "keys": [
                {
                    "key_id": self.key_id,
                    "algorithm": "Ed25519",
                    "public_key_hex": self._public_key_hex,
                    "valid_from": (datetime.utcnow() - timedelta(days=1)).isoformat(),
                    "valid_until": (datetime.utcnow() + timedelta(days=365)).isoformat(),
                }
            ]
        }

    def list_sops(self, status: str = "published", tenant_id: str = "tenant-northwind") -> List[Dict[str, Any]]:
        """GET /api/v1/exec/sops?status=published"""
        if self._outage_mode:
            raise HubConnectionError("Hub service unreachable (HTTP 503)")
        results = []
        for sop_id, item in self._sops.items():
            if item["ref"].tenant_id == tenant_id and item["status"].value.lower() == status.lower():
                ref = item["ref"]
                results.append({
                    "sop_id": ref.sop_id,
                    "version": ref.version,
                    "title": ref.title,
                    "classification": ref.classification.value,
                    "canonical_hash": ref.canonical_hash,
                    "status": item["status"].value,
                    "description": ref.description,
                    "trigger_words": list(ref.trigger_words),
                    "required_entities": list(ref.required_entities),
                    "category": ref.category,
                    "source_format": ref.source_format,
                })
        return results

    def get_sop_version(self, sop_id: str, version: str) -> SignedSOPPayload:
        """GET /api/v1/exec/sops/{id}/versions/{ver}"""
        if self._outage_mode:
            raise HubConnectionError("Hub service unreachable (HTTP 503)")
        if sop_id not in self._sops or self._sops[sop_id]["ref"].version != version:
            raise KeyError(f"SOP '{sop_id}' version '{version}' not found")

        item = self._sops[sop_id]
        sig = "0" * 128 if self._tamper_mode else item["signature"]

        return SignedSOPPayload(
            sop=item["ref"],
            body_json=item["body_json"],
            canonical_sha256=item["canonical_sha256"],
            ed25519_signature=sig,
            key_id=self.key_id,
            status=item["status"],
            signed_at=datetime.utcnow(),
        )

    def get_sop_status(self, sop_id: str) -> Dict[str, Any]:
        """GET /api/v1/exec/sops/{id}/status"""
        if self._outage_mode:
            raise HubConnectionError("Hub service unreachable (HTTP 503)")
        if sop_id not in self._sops:
            raise KeyError(f"SOP '{sop_id}' not found")

        item = self._sops[sop_id]
        return {
            "sop_id": sop_id,
            "version": item["ref"].version,
            "canonical_hash": item["canonical_sha256"],
            "status": item["status"].value,
        }

    def submit_sop_request(
        self,
        tenant_id: str,
        issue_id: str,
        title: str,
        reason: str,
        requester_id: str,
    ) -> Dict[str, Any]:
        """POST /api/v1/exec/sop-requests: create a draft request in the Hub review queue."""
        if self._outage_mode:
            raise HubConnectionError("Hub service unreachable (HTTP 503)")

        req = {
            "request_id": f"SOPREQ-{uuid.uuid4().hex[:8]}",
            "tenant_id": tenant_id,
            "issue_id": issue_id,
            "title": title,
            "reason": reason,
            "requester_id": requester_id,
            "status": "DRAFT_REVIEW_QUEUED",
            "created_at": datetime.utcnow().isoformat(),
        }
        self._sop_requests.append(req)
        return req

    def emit_signed_webhook(
        self,
        event_type: str,
        sop_id: str,
        tenant_id: Optional[str] = None,
        sent_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Emit an Ed25519-signed Hub webhook payload forsop lifecycle events."""
        item = self._sops.get(sop_id)
        resolved_tenant = tenant_id or (item["ref"].tenant_id if item else "tenant-northwind")
        sop_version = item["ref"].version if item else None
        ts = (sent_at or datetime.utcnow()).isoformat()
        event_id = f"WH-{uuid.uuid4().hex[:8]}"

        signed_body = {
            "event_id": event_id,
            "event_type": event_type,
            "tenant_id": resolved_tenant,
            "sop_id": sop_id,
            "sop_version": sop_version,
            "sent_at": ts,
        }
        signature = sign_canonical_payload(self._private_key_hex, signed_body)
        return {
            **signed_body,
            "signature": signature,
            "key_id": self.key_id,
        }

