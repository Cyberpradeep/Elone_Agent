"""Intake & Understanding Agent (Module A5).

Ingests raw incident tickets, performs security fencing, integrates domain
asset lookups from shared/asset_lookup.py, validates contracts.issue.Issue,
and enforces catalog retrieval thresholds.
"""

import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel

from contracts.issue import Issue, IssuePriorityEnum, IssueSourceEnum
from contracts.sop import SOPReference
from contracts.state import EngineStateEnum
from shared.asset_lookup import extract_and_lookup_asset, lookup_asset_by_identifier
from agents.a1_understanding.sanitizer import (
    detect_prompt_injection,
    sanitize_and_fence_text,
    scrub_sensitive_secrets,
)
from agents.a1_understanding.retrieval import (
    match_sop_catalog,
    rank_top_k_candidates,
    RetrievalResult,
)
from agents.a1_understanding.classifier import SafeLLMA1TriageClient


class IntakeResult(BaseModel):
    """Result of intake triage, asset resolution, and catalog gating."""
    issue: Issue
    matched_sop: Optional[SOPReference]
    match_confidence: float
    workflow_state: EngineStateEnum
    prompt_injection_detected: bool
    status_reason: str
    catalog_cache_hit: bool = False
    detected_intent: Optional[str] = None
    match_source: str = "deterministic"
    model_name: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0


def _extract_email(text: str) -> Optional[str]:
    """Extract first valid email address from raw text."""
    match = re.search(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", text)
    return match.group(0) if match else None


_ALLOWED_KV_ENTITY_KEYS = {
    "executable", "service_name", "gateway_ip", "port", "employee_id",
    "manager_name", "department", "phone_last4", "ticket_id", "hostname",
}


_SECRET_ENTITY_KEYS = {"password", "secret", "token", "api_key", "authorization", "routing_key"}


def _extract_ticket_entities(raw_text: str, issue_id: str, enriched: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically extract safe domain entities needed by ingestion .md SOPs."""
    entities = dict(enriched)
    text = raw_text or ""
    entities.setdefault("ticket_id", issue_id)
    if "emp_id" in entities and "employee_id" not in entities:
        entities["employee_id"] = entities["emp_id"]

    # Explicit key=value pairs (supports arbitrary future .md required_entities) and known key: value pairs
    for key, sep, raw_val in re.findall(
        r"\b([a-z][a-z0-9_]{1,32})\s*([:=])\s*([^\r\n,;&|`$()<>]{1,80})",
        text,
        flags=re.IGNORECASE,
    ):
        norm_key = key.lower()
        if any(s in norm_key for s in _SECRET_ENTITY_KEYS) or norm_key in entities:
            continue
        if sep == "=" or norm_key in _ALLOWED_KV_ENTITY_KEYS:
            entities[norm_key] = raw_val.strip().strip("'\"")

    if "executable" not in entities:
        exe_match = re.search(r"\b([A-Za-z0-9_.-]+\.exe)\b", text)
        if exe_match:
            entities["executable"] = exe_match.group(1)

    if "employee_id" not in entities:
        emp_match = re.search(r"\b(EL-\d{3,6})\b", text, flags=re.IGNORECASE)
        if emp_match:
            entities["employee_id"] = emp_match.group(1).upper()

    if "port" not in entities:
        port_match = re.search(r"\bport\s+(\d{2,5})\b", text, flags=re.IGNORECASE)
        if port_match:
            entities["port"] = port_match.group(1)

    if "gateway_ip" not in entities:
        ip_match = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", text)
        if ip_match:
            entities["gateway_ip"] = ip_match.group(1)

    if "service_name" not in entities:
        svc_match = re.search(r"\bservice\s+([A-Za-z0-9_.-]{2,48})\b", text, flags=re.IGNORECASE)
        if svc_match and svc_match.group(1).lower() not in {"is", "down", "stuck", "stopped", "recovery", "unresponsive", "failed"}:
            entities["service_name"] = svc_match.group(1)

    return entities


def intake_ticket(
    raw_text: str,
    tenant_id: str,
    issue_id: str,
    customer_email: Optional[str] = None,
    source: IssueSourceEnum = IssueSourceEnum.MANUAL,
    priority: IssuePriorityEnum = IssuePriorityEnum.P3_MEDIUM,
    catalog: Optional[List[SOPReference]] = None,
    knowledge_cache: Optional[Any] = None,
    hub_client: Optional[Any] = None,
    llm_classifier: Optional[SafeLLMA1TriageClient] = None,
) -> IntakeResult:
    """Ingest, sanitize, enrich with asset inventory, and match to SOP catalog."""
    # 1. Prompt Injection Scanning
    injection_detected, matched_patterns = detect_prompt_injection(raw_text)

    # 2. Sanitization, Secret Scrubbing, and Delimiter Fencing
    sanitized_body = sanitize_and_fence_text(raw_text)

    # 3. Domain Asset & Inventory Lookup + Ingestion Entity Extraction
    enriched_entities = extract_and_lookup_asset(raw_text)
    if "password" in enriched_entities:
        enriched_entities.pop("password")

    # 4. Resolve Customer Email
    resolved_email = customer_email or enriched_entities.get("email") or _extract_email(raw_text)
    if not resolved_email:
        resolved_email = "requester@internal.corp"
    enriched_entities.setdefault("email", resolved_email)
    enriched_entities = _extract_ticket_entities(raw_text, issue_id, enriched_entities)

    # 5. Build Immutable Issue Contract Model
    issue = Issue(
        issue_id=issue_id,
        tenant_id=tenant_id,
        source=source,
        raw_text=raw_text,
        sanitized_text=sanitized_body,
        customer_email=resolved_email,
        priority=priority,
        entities=enriched_entities,
    )

    # 6. SOP Catalog Resolution (KnowledgeCache -> HubClient) & Confidence Gate
    resolved_catalog = catalog
    cache_hit = False
    if resolved_catalog is None and knowledge_cache is not None:
        cached_refs = knowledge_cache.get_catalog(tenant_id)
        if cached_refs is not None:
            resolved_catalog = cached_refs
            cache_hit = True
        elif hub_client is not None:
            resolved_catalog = hub_client.list_published_sops(tenant_id)
            knowledge_cache.put_catalog(tenant_id, resolved_catalog)

    matched_sop: Optional[SOPReference] = None
    confidence = 0.0
    workflow_state = EngineStateEnum.TRIAGED
    reason = "Ticket successfully ingested and triaged."
    detected_intent: Optional[str] = None
    match_source = "deterministic"
    model_name: Optional[str] = None
    tokens_in = 0
    tokens_out = 0

    if injection_detected:
        reason = f"Security Warning: Prompt injection pattern detected: {matched_patterns}. Body was fenced."
    if resolved_catalog:
        use_deterministic = True
        if llm_classifier is not None and not injection_detected:
            top_k = rank_top_k_candidates(raw_text, resolved_catalog, tenant_id=tenant_id)
            llm_out = llm_classifier.classify(sanitized_body, [c.sop for c in top_k], tenant_id=tenant_id)
            model_name = llm_out.model_name
            tokens_in = llm_out.tokens_in
            tokens_out = llm_out.tokens_out
            if not llm_out.used_fallback:
                use_deterministic = False
                matched_sop = llm_out.matched_sop
                confidence = llm_out.confidence
                detected_intent = llm_out.detected_intent
                reason = llm_out.status_reason
                match_source = "llm"
                workflow_state = EngineStateEnum.NEEDS_HUMAN if llm_out.requires_human else EngineStateEnum.TRIAGED
            else:
                match_source = "deterministic_fallback"

        if use_deterministic:
            retrieval: RetrievalResult = match_sop_catalog(raw_text, resolved_catalog, tenant_id=tenant_id)
            matched_sop = retrieval.matched_sop
            confidence = retrieval.confidence
            reason = retrieval.status_reason
            workflow_state = EngineStateEnum.NEEDS_HUMAN if retrieval.requires_human else EngineStateEnum.TRIAGED

    return IntakeResult(
        issue=issue,
        matched_sop=matched_sop,
        match_confidence=confidence,
        workflow_state=workflow_state,
        prompt_injection_detected=injection_detected,
        status_reason=reason,
        catalog_cache_hit=cache_hit,
        detected_intent=detected_intent,
        match_source=match_source,
        model_name=model_name,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )
