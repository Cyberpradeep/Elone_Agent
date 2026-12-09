"""Unified Cross-Track Engine Runtime (PR-17).

Wires Track A governance, planning, policy, autonomy, and approvals with Track B
discovery, locks, execution, verification, audit, evidence, and reporting into one
fail-closed runtime without modifying Track B internals.
"""

import logging, re, time, uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict, Field

from agents.a1_understanding.classifier import SafeLLMA1TriageClient
from agents.a1_understanding.intake import IntakeResult, intake_ticket
from agents.a2_planning.bindings import BindingRegistry
from agents.a2_planning.planner import DeterministicPlanner
from agents.a3_discovery.cmdb import Cmdb, synthetic_pilot_cmdb
from agents.a3_discovery.discovery import ToolDiscovery
from agents.a3_discovery.locks import InMemoryLockManager
from agents.a4_policy.advisory import SafeLLMAdvisoryClient
from agents.a4_policy.engine import PlanPolicyEvaluation, PolicyEngine
from agents.a5_execution.executor import StepContext, StepExecutor
from agents.a6_verification import RunSummarizer, RunSummary, StepVerifier, decide_final_status
from approvals.engine import ApprovalManager
from audit import AuditDatabase, EvidenceStore, ReportGenerator, RunReport, SqliteAuditStore, store_run_evidence
from cache import KnowledgeCache, PlanCache
from contracts.approval import ApprovalRequest
from agents.execution.conditions import evaluate_condition
from contracts.audit import AuditEventTypeEnum
from contracts.discovery import DiscoveryReport
from contracts.execution import StepExecutionResult, StepStatusEnum, compute_idempotency_key
from contracts.issue import IssuePriorityEnum, IssueSourceEnum
from contracts.plan import ExecutionPlan
from contracts.policy import EnvironmentEnum, RiskLevelEnum
from contracts.sop import SOPReference, SignedSOPPayload
from contracts.state import EngineStateEnum
from contracts.verification import FinalStatusEnum, RunOutcome, StepVerification
from events.telemetry import TelemetryCollector, agent_span, get_tracer
from hub_client.client import check_sop_clearance_or_raise, scan_sop_payload_secrets_or_raise
from hub_client.crypto import verify_canonical_signature_or_raise
from hub_client.mock_hub import MockHubService
from orchestrator.kill_switch import GLOBAL_KILL_SWITCH, KillSwitch
from orchestrator.lifecycle import GLOBAL_PAUSE_CONTROLLER, PauseController
from orchestrator.md_flow import (
    extract_variables_from_instruction,
    resolve_runtime_step_parameters,
)
from orchestrator.output_validator import (
    SafeStepOutputValidator,
    StepDecisionEnum,
)
from orchestrator.pre_step_guard import verify_pre_step_guard
from orchestrator.state_graph import ExecutionModeEnum
from tools.adapters.mock import build_mock_registry
from tools.registry.registry import ToolRegistry

logger = logging.getLogger(__name__)
_HOSTNAME_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b")
_PRIORITY_SHORT = {IssuePriorityEnum.P1_CRITICAL: "P1", IssuePriorityEnum.P2_HIGH: "P2", IssuePriorityEnum.P3_MEDIUM: "P3", IssuePriorityEnum.P4_LOW: "P4"}
_TERMINAL_STEP_FAILURES = {StepStatusEnum.FAILED, StepStatusEnum.BLOCKED, StepStatusEnum.STOPPED, StepStatusEnum.OUTCOME_UNKNOWN}
_OUTCOME_TO_STATE = {
    FinalStatusEnum.SUCCESS: EngineStateEnum.COMPLETED, FinalStatusEnum.FAILED: EngineStateEnum.NEEDS_HUMAN,
    FinalStatusEnum.NEEDS_HUMAN_INTERVENTION: EngineStateEnum.NEEDS_HUMAN,
    FinalStatusEnum.BLOCKED: EngineStateEnum.STOPPED_SECURITY_BLOCKED, FinalStatusEnum.STOPPED: EngineStateEnum.STOPPED_KILL_SWITCH,
}


class _MockHubClientAdapter:
    """Adapts MockHubService to the strict HubClient verification contract."""

    def __init__(self, service: MockHubService):
        self._svc = service

    def list_published_sops(self, tenant_id: str) -> List[SOPReference]:
        return [
            SOPReference(
                sop_id=i["sop_id"],
                version=i["version"],
                canonical_hash=i["canonical_hash"],
                title=i["title"],
                classification=i["classification"],
                tenant_id=tenant_id,
                description=i.get("description"),
                trigger_words=list(i.get("trigger_words") or []),
                required_entities=list(i.get("required_entities") or []),
                category=i.get("category"),
                source_format=i.get("source_format"),
            )
            for i in self._svc.list_sops(status="published", tenant_id=tenant_id)
        ]

    def get_sop_by_id(self, sop_id: str, tenant_id: str, requester_clearance: Optional[int] = None) -> SignedSOPPayload:
        matches = [s for s in self._svc.list_sops(status="published", tenant_id=tenant_id) if s["sop_id"] == sop_id]
        if not matches:
            raise KeyError(f"SOP '{sop_id}' not found for tenant '{tenant_id}'")
        payload = self._svc.get_sop_version(sop_id, matches[0]["version"])
        if payload.sop.tenant_id != tenant_id:
            raise PermissionError(f"Cross-tenant access denied for '{sop_id}'")
        pub_key = self._svc.get_signing_keys()["keys"][0]["public_key_hex"]
        verify_canonical_signature_or_raise(pub_key, payload.ed25519_signature, payload.body_json, context=f"SOP {sop_id}")
        scan_sop_payload_secrets_or_raise(sop_id, payload.body_json)
        if requester_clearance is not None:
            check_sop_clearance_or_raise(payload.sop.classification, requester_clearance)
        return payload

    def get_sop_status(self, sop_id: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        return self._svc.get_sop_status(sop_id)


class EngineRunResult(BaseModel):
    """Structured result returned after running or advancing a ticket through EngineRuntime."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: str
    issue_id: str
    tenant_id: str
    workflow_state: EngineStateEnum
    effective_mode: ExecutionModeEnum
    environment: EnvironmentEnum
    plan: Optional[ExecutionPlan] = None
    discovery: Optional[DiscoveryReport] = None
    policy: Optional[PlanPolicyEvaluation] = None
    approval_request: Optional[ApprovalRequest] = None
    step_results: List[StepExecutionResult] = Field(default_factory=list)
    verifications: List[StepVerification] = Field(default_factory=list)
    outcome: Optional[RunOutcome] = None
    summary: Optional[RunSummary] = None
    report: Optional[RunReport] = None
    blocked_reason: Optional[str] = None


@dataclass
class _RunContext:
    run_id: str
    issue_id: str
    tenant_id: str
    effective_mode: ExecutionModeEnum
    environment: EnvironmentEnum
    sop: SignedSOPPayload
    plan: ExecutionPlan
    discovery: DiscoveryReport
    policy: PlanPolicyEvaluation
    approval_request: Optional[ApprovalRequest] = None
    entities: Dict[str, Any] = field(default_factory=dict)
    variables: Dict[str, Any] = field(default_factory=dict)
    step_results: List[StepExecutionResult] = field(default_factory=list)
    verifications: List[StepVerification] = field(default_factory=list)
    run_started_perf: float = field(default_factory=time.perf_counter)
    completed_steps: int = 0


class EngineRuntime:
    """Single-process runtime connecting Track A governance with Track B execution and audit."""

    def __init__(
        self, *,
        hub_service: Optional[MockHubService] = None, hub_client: Optional[Any] = None,
        registry: Optional[ToolRegistry] = None, cmdb: Optional[Cmdb] = None,
        locks: Optional[InMemoryLockManager] = None, db: Optional[AuditDatabase] = None,
        audit_store: Optional[SqliteAuditStore] = None, evidence_store: Optional[EvidenceStore] = None,
        issues: Optional[Any] = None, binding_registry: Optional[BindingRegistry] = None,
        approval_manager: Optional[ApprovalManager] = None, scorecard: Optional[Any] = None,
        mode_router: Optional[Any] = None, policy_engine: Optional[PolicyEngine] = None,
        advisory_client: Optional[SafeLLMAdvisoryClient] = None, knowledge_cache: Optional[KnowledgeCache] = None,
        plan_cache: Optional[PlanCache] = None, kill_switch: Optional[KillSwitch] = None,
        pause_controller: Optional[PauseController] = None, summarizer: Optional[RunSummarizer] = None,
        a1_classifier: Optional[SafeLLMA1TriageClient] = None,
        output_validator: Optional[SafeStepOutputValidator] = None,
        telemetry: Optional[TelemetryCollector] = None, tracer: Optional[Any] = None,
        sleep: Callable[[float], None] = lambda _: None, call_timeout_seconds: Optional[float] = 1.0,
    ):
        self.mock_hub = hub_service or MockHubService()
        self.hub_client = hub_client or _MockHubClientAdapter(self.mock_hub)
        self.registry = registry if registry is not None else build_mock_registry(hang_seconds=0.05)[0]
        self._explicit_cmdb, self._cmdb_cache = cmdb, {}
        self.locks = locks or InMemoryLockManager()
        self.db = db or AuditDatabase(":memory:")
        self.audit_store = audit_store or SqliteAuditStore(self.db)
        self.evidence_store = evidence_store or EvidenceStore(self.db)
        if issues is None:
            from api.console_services import IssueBoard
            issues = IssueBoard()
        self.issues = issues
        self.knowledge_cache = knowledge_cache if knowledge_cache is not None else KnowledgeCache()
        self.plan_cache = plan_cache if plan_cache is not None else PlanCache()
        self.a1_classifier = a1_classifier
        self.output_validator = output_validator or SafeStepOutputValidator()
        if binding_registry is None and hasattr(self.mock_hub, "register_all_bindings"):
            effective_bindings = BindingRegistry()
            self.mock_hub.register_all_bindings(effective_bindings)
        else:
            effective_bindings = binding_registry
        self.planner = DeterministicPlanner(registry=effective_bindings, plan_cache=self.plan_cache)
        self.policy_engine, self.advisory_client = policy_engine or PolicyEngine(), advisory_client
        self.approval_manager = approval_manager or ApprovalManager()
        if scorecard is None:
            from autonomy.scorecard import AutonomyScorecard
            scorecard = AutonomyScorecard()
        self.scorecard = scorecard
        if mode_router is None:
            from autonomy.modes import ModeRouter
            mode_router = ModeRouter(self.scorecard)
        self.mode_router = mode_router
        self.kill_switch = kill_switch or GLOBAL_KILL_SWITCH
        self.pause_controller = pause_controller or GLOBAL_PAUSE_CONTROLLER
        self.executor = StepExecutor(
            self.registry, self.locks, self.audit_store,
            kill_switch=self.kill_switch, sleep=sleep, call_timeout_seconds=call_timeout_seconds,
        )
        self.verifier = StepVerifier(self.registry, self.audit_store, sleep=sleep, call_timeout_seconds=call_timeout_seconds)
        self.summarizer = summarizer or RunSummarizer(None)
        self.telemetry = telemetry or TelemetryCollector()
        self.tracer = tracer or get_tracer()
        self.report_generator = ReportGenerator(self.audit_store, self.evidence_store)
        self._runs: Dict[Tuple[str, str], _RunContext] = {}

    def _cmdb_for(self, tenant_id: str) -> Cmdb:
        if self._explicit_cmdb is not None:
            return self._explicit_cmdb
        return self._cmdb_cache.setdefault(tenant_id, synthetic_pilot_cmdb(tenant_id))

    def _discovery_for(self, tenant_id: str) -> ToolDiscovery:
        return ToolDiscovery(self.registry, self._cmdb_for(tenant_id), self.locks)

    def _audit(self, event_type: AuditEventTypeEnum, issue_id: str, tenant_id: str, actor: str, payload: Dict[str, Any]) -> None:
        logging.getLogger(__name__).info("[%s] issue=%s actor=%s %s", event_type.value, issue_id, actor, payload)
        self.audit_store.record(event_type, issue_id, tenant_id, actor, payload)

    def _is_killed(self, tenant_id: str, issue_id: str) -> bool:
        return self.kill_switch.is_global_engaged() or self.kill_switch.is_thread_stopped(issue_id) or self.kill_switch.is_thread_stopped(f"{tenant_id}:{issue_id}")

    def _is_paused(self, tenant_id: str, issue_id: str) -> bool:
        return self.pause_controller.is_paused(f"{tenant_id}:{issue_id}") or self.pause_controller.is_paused(issue_id)

    def _resolve_issue_hostname(self, intake: IntakeResult, raw_text: str, tenant_id: str) -> Any:
        issue = intake.issue
        if issue.entities.get("hostname"):
            return issue
        cmdb = self._cmdb_for(tenant_id)
        for token in _HOSTNAME_TOKEN_RE.findall(raw_text or ""):
            rec = cmdb.lookup(token, tenant_id)
            if rec is not None:
                return issue.model_copy(update={"entities": {**issue.entities, "hostname": rec.hostname}})
        return issue

    @staticmethod
    def _ctx_result(ctx: _RunContext, state: EngineStateEnum, blocked_reason: Optional[str] = None) -> EngineRunResult:
        return EngineRunResult(
            run_id=ctx.run_id, issue_id=ctx.issue_id, tenant_id=ctx.tenant_id, workflow_state=state,
            effective_mode=ctx.effective_mode, environment=ctx.environment, plan=ctx.plan,
            discovery=ctx.discovery, policy=ctx.policy, approval_request=ctx.approval_request,
            step_results=list(ctx.step_results), verifications=list(ctx.verifications), blocked_reason=blocked_reason,
        )

    def _finalize(
        self, *,
        run_id: str, issue_id: str, tenant_id: str, effective_mode: ExecutionModeEnum,
        environment: EnvironmentEnum, plan: Optional[ExecutionPlan],
        discovery: Optional[DiscoveryReport] = None, policy: Optional[PlanPolicyEvaluation] = None,
        approval_request: Optional[ApprovalRequest] = None, results: Optional[List[StepExecutionResult]] = None,
        verifications: Optional[List[StepVerification]] = None, blocked_reason: Optional[str] = None,
        override_state: Optional[EngineStateEnum] = None, record_scorecard: bool = False, sop_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
    ) -> EngineRunResult:
        res_list, ver_list = results or [], verifications or []
        store_run_evidence(self.evidence_store, res_list, ver_list)
        outcome = decide_final_status(issue_id, tenant_id, plan, res_list, ver_list, blocked_reason=blocked_reason)
        if record_scorecard and sop_id:
            self.scorecard.record_run(sop_id, success=(outcome.final_status == FinalStatusEnum.SUCCESS), mode=effective_mode, reason=blocked_reason, environment=environment)
        ev = AuditEventTypeEnum.RUN_COMPLETED if outcome.final_status == FinalStatusEnum.SUCCESS else AuditEventTypeEnum.RUN_STOPPED
        self._audit(ev, issue_id, tenant_id, "engine_runtime", {
            "final_status": outcome.final_status.value,
            "reasons": list(outcome.reasons),
            "steps_executed": len(res_list),
            "steps_total": len(plan.steps) if plan else 0,
            "duration_ms": duration_ms,
        })
        with agent_span(self.telemetry, self.tracer, tenant_id, issue_id, "a6_verifier", "Summarize run outcome"):
            summary = self.summarizer.summarize(outcome, plan, res_list, ver_list)
        report = self.report_generator.build(outcome, plan, res_list, ver_list, summary.text, summary.generated_by)
        state = override_state or _OUTCOME_TO_STATE.get(outcome.final_status, EngineStateEnum.NEEDS_HUMAN)
        self.issues.set_outcome(outcome, state=state.value)
        return EngineRunResult(
            run_id=run_id, issue_id=issue_id, tenant_id=tenant_id, workflow_state=state,
            effective_mode=effective_mode, environment=environment, plan=plan, discovery=discovery,
            policy=policy, approval_request=approval_request, step_results=res_list,
            verifications=ver_list, outcome=outcome, summary=summary, report=report, blocked_reason=blocked_reason,
        )

    def _finalize_ctx(self, ctx: _RunContext, **kw: Any) -> EngineRunResult:
        duration_ms = max(0, int((time.perf_counter() - ctx.run_started_perf) * 1000))
        return self._finalize(
            run_id=ctx.run_id, issue_id=ctx.issue_id, tenant_id=ctx.tenant_id,
            effective_mode=ctx.effective_mode, environment=ctx.environment, plan=ctx.plan,
            discovery=ctx.discovery, policy=ctx.policy, approval_request=ctx.approval_request,
            results=list(ctx.step_results), verifications=list(ctx.verifications), sop_id=ctx.sop.sop.sop_id,
            duration_ms=duration_ms, **kw,
        )

    def _abort_pre_plan(self, run_id: str, issue_id: str, tenant_id: str, mode: ExecutionModeEnum, reason: str, state: EngineStateEnum) -> EngineRunResult:
        return self._finalize(run_id=run_id, issue_id=issue_id, tenant_id=tenant_id, effective_mode=mode, environment=EnvironmentEnum.DEV, plan=None, blocked_reason=reason, override_state=state)

    def start_run(
        self, *,
        issue_id: str, tenant_id: str, raw_text: str,
        priority: IssuePriorityEnum = IssuePriorityEnum.P3_MEDIUM,
        source: IssueSourceEnum = IssueSourceEnum.MANUAL, customer_email: Optional[str] = None,
        requested_mode: ExecutionModeEnum = ExecutionModeEnum.SUPERVISED,
        requester_id: str = "system_intake", requester_clearance: Optional[int] = None,
        cmdb_context: Optional[Dict[str, Any]] = None,
    ) -> EngineRunResult:
        from api.console_services import IssueSummary
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        run_started_perf = time.perf_counter()
        self.issues.upsert(IssueSummary(
            issue_id=issue_id, tenant_id=tenant_id, title=(raw_text or issue_id)[:120],
            priority=_PRIORITY_SHORT[priority], state=EngineStateEnum.RECEIVED.value,
        ))
        if self._is_killed(tenant_id, issue_id):
            self._audit(AuditEventTypeEnum.ISSUE_RECEIVED, issue_id, tenant_id, "a1_intake", {
                "source": source.value,
                "priority": _PRIORITY_SHORT[priority],
                "requested_mode": requested_mode.value,
                "raw_text_preview": (raw_text or "")[:180],
            })
            return self._abort_pre_plan(run_id, issue_id, tenant_id, requested_mode, "KILL_SWITCH_ENGAGED", EngineStateEnum.STOPPED_KILL_SWITCH)

        try:
            a1_t0 = time.perf_counter()
            with agent_span(self.telemetry, self.tracer, tenant_id, issue_id, "a1_intake", "Intake, sanitize, and match SOP") as a1_span:
                intake = intake_ticket(
                    raw_text=raw_text, tenant_id=tenant_id, issue_id=issue_id, customer_email=customer_email,
                    source=source, priority=priority, knowledge_cache=self.knowledge_cache,
                    hub_client=self.hub_client, llm_classifier=self.a1_classifier,
                )
                if intake.model_name and (intake.tokens_in or intake.tokens_out):
                    a1_span.add_tokens(intake.model_name, intake.tokens_in, intake.tokens_out)
                if intake.prompt_injection_detected:
                    a1_span.set_error("PROMPT_INJECTION_DETECTED")
            a1_ms = max(0, int((time.perf_counter() - a1_t0) * 1000))
            safe_entities = {
                k: str(v)[:80]
                for k, v in (intake.issue.entities or {}).items()
                if not any(s in k.lower() for s in ("password", "secret", "token", "key"))
            }
            self._audit(AuditEventTypeEnum.ISSUE_RECEIVED, issue_id, tenant_id, "a1_intake", {
                "source": source.value,
                "priority": _PRIORITY_SHORT[priority],
                "requested_mode": requested_mode.value,
                "raw_text_preview": (raw_text or "")[:180],
                "match_source": intake.match_source,
                "matched_sop": intake.matched_sop.sop_id if intake.matched_sop else None,
                "confidence": round(float(intake.match_confidence), 3),
                "detected_intent": intake.detected_intent,
                "entities": safe_entities,
                "prompt_injection_detected": intake.prompt_injection_detected,
                "catalog_cache_hit": intake.catalog_cache_hit,
                "status_reason": intake.status_reason[:240],
                "duration_ms": a1_ms,
            })
            logger.info(
                "[A1_TRIAGE] issue=%s source=%s intent=%s matched_sop=%s confidence=%.2f",
                issue_id, intake.match_source, intake.detected_intent,
                intake.matched_sop.sop_id if intake.matched_sop else "NONE", intake.match_confidence,
            )
        except Exception as exc:
            self._audit(AuditEventTypeEnum.ISSUE_RECEIVED, issue_id, tenant_id, "a1_intake", {
                "source": source.value,
                "priority": _PRIORITY_SHORT[priority],
                "raw_text_preview": (raw_text or "")[:180],
                "error": str(exc)[:240],
            })
            return self._abort_pre_plan(run_id, issue_id, tenant_id, requested_mode, f"INTAKE_FAILED: {exc}", EngineStateEnum.STOPPED_SECURITY_BLOCKED)

        if intake.prompt_injection_detected or intake.matched_sop is None:
            st = EngineStateEnum.STOPPED_SECURITY_BLOCKED if intake.prompt_injection_detected else EngineStateEnum.NEEDS_HUMAN
            return self._abort_pre_plan(run_id, issue_id, tenant_id, requested_mode, intake.status_reason, st)

        try:
            a2_t0 = time.perf_counter()
            with agent_span(self.telemetry, self.tracer, tenant_id, issue_id, "a2_planner", f"Build plan for {intake.matched_sop.sop_id}"):
                signed_sop = self.hub_client.get_sop_by_id(intake.matched_sop.sop_id, tenant_id, requester_clearance=requester_clearance)
                issue = self._resolve_issue_hostname(intake, raw_text, tenant_id)
                plan = self.planner.build_plan(issue, signed_sop, cmdb_context=cmdb_context)
            a2_ms = max(0, int((time.perf_counter() - a2_t0) * 1000))
        except Exception as exc:
            return self._abort_pre_plan(run_id, issue_id, tenant_id, requested_mode, f"PLAN_OR_HUB_BLOCKED: {exc}", EngineStateEnum.STOPPED_SECURITY_BLOCKED)

        self.issues.update(tenant_id, issue_id, sop_id=signed_sop.sop.sop_id, steps_total=len(plan.steps), state=EngineStateEnum.PLANNED.value)
        self._audit(AuditEventTypeEnum.PLAN_GENERATED, issue_id, tenant_id, "a2_planner", {
            "sop_id": signed_sop.sop.sop_id,
            "version": signed_sop.sop.version,
            "plan_hash": plan.plan_hash,
            "steps_total": len(plan.steps),
            "steps_summary": [{"step": s.step_number, "title": s.title, "tool": f"{s.tool_name}.{s.operation}", "execute_if": s.execute_if} for s in plan.steps],
            "duration_ms": a2_ms,
        })

        a3_t0 = time.perf_counter()
        with agent_span(self.telemetry, self.tracer, tenant_id, issue_id, "a3_discovery", "CMDB & tool readiness discovery"):
            discovery = self._discovery_for(tenant_id).discover(plan, tenant_id)
        a3_ms = max(0, int((time.perf_counter() - a3_t0) * 1000))
        env = discovery.target_environment or EnvironmentEnum.DEV
        self._audit(AuditEventTypeEnum.TOOL_INVOKED, issue_id, tenant_id, "a3_discovery", {
            "phase": "discovery",
            "target_environment": env.value,
            "steps_ready": sum(1 for s in discovery.steps if s.ready),
            "steps_total": len(discovery.steps),
            "blocked_reasons": [r for s in discovery.steps for r in s.blocked_reasons],
            "hosts": sorted({s.target for s in discovery.steps if s.target}),
            "duration_ms": a3_ms,
        })

        a4_t0 = time.perf_counter()
        with agent_span(self.telemetry, self.tracer, tenant_id, issue_id, "a4_policy", f"Evaluate policy in {env.value}"):
            advisories = self.advisory_client.get_advisories(plan).advisories if self.advisory_client else None
            policy = self.policy_engine.evaluate_plan(plan, env, llm_advisories=advisories)
        a4_ms = max(0, int((time.perf_counter() - a4_t0) * 1000))
        eval_plan = policy.evaluated_plan
        from api.routes_plans import GLOBAL_PLAN_REGISTRY
        GLOBAL_PLAN_REGISTRY.register_plan(issue_id, eval_plan, tenant_id, requester_id)
        eff_mode, mode_reason = self.mode_router.resolve_mode(signed_sop.sop.sop_id, requested_mode, env)
        self.issues.update(tenant_id, issue_id, mode=eff_mode.value, state=EngineStateEnum.POLICY_EVALUATED.value)
        self._audit(AuditEventTypeEnum.POLICY_EVALUATED, issue_id, tenant_id, "a4_policy", {
            "environment": env.value,
            "overall_risk": int(policy.overall_risk),
            "requires_human_approval": policy.requires_human_approval,
            "required_approver_count": policy.required_approver_count,
            "effective_mode": eff_mode.value,
            "mode_reason": mode_reason,
            "step_decisions": [
                {"step": d.step_number, "base": int(d.base_risk), "evaluated": int(d.evaluated_risk), "reason": d.policy_reason}
                for d in policy.step_decisions
            ],
            "duration_ms": a4_ms,
        })

        ctx = _RunContext(run_id=run_id, issue_id=issue_id, tenant_id=tenant_id, effective_mode=eff_mode,
                          environment=env, sop=signed_sop, plan=eval_plan, discovery=discovery, policy=policy,
                          entities=dict(issue.entities), run_started_perf=run_started_perf)
        self._runs[(tenant_id, issue_id)] = ctx

        if eff_mode == ExecutionModeEnum.SHADOW:
            return self._finalize_ctx(ctx, blocked_reason="SHADOW_MODE_DRY_RUN_COMPLETE", override_state=EngineStateEnum.COMPLETED)
        if policy.requires_human_approval or eff_mode == ExecutionModeEnum.SUPERVISED:
            req = self.approval_manager.create_request(eval_plan, requester_id=requester_id, required_clearance=signed_sop.sop.classification.value)
            ctx.approval_request = req
            self.issues.update(tenant_id, issue_id, state=EngineStateEnum.AWAITING_APPROVAL.value)
            self._audit(AuditEventTypeEnum.APPROVAL_REQUESTED, issue_id, tenant_id, requester_id, {
                "request_id": req.request_id, "plan_hash": eval_plan.plan_hash,
                "required_approvers": policy.required_approver_count, "risk_level": int(req.risk_level),
            })
            return self._ctx_result(ctx, EngineStateEnum.AWAITING_APPROVAL)
        return self._execute_and_finalize(ctx)

    def approve_and_resume(
        self, issue_id: str, tenant_id: str, *, approver_id: str, approver_roles: List[str], approver_clearance: str = "RESTRICTED",
    ) -> EngineRunResult:
        ctx = self._runs[(tenant_id, issue_id)]
        if ctx.approval_request is None:
            raise ValueError(f"No pending approval request for {tenant_id}/{issue_id}")
        self.approval_manager.submit_approval(
            ctx.approval_request.request_id, approver_id, approver_roles=approver_roles, approver_clearance=approver_clearance,
        )
        self._audit(AuditEventTypeEnum.APPROVAL_GRANTED, issue_id, tenant_id, approver_id, {
            "request_id": ctx.approval_request.request_id, "roles": list(approver_roles), "plan_hash": ctx.plan.plan_hash,
        })
        rec = self.approval_manager.get_record(ctx.approval_request.request_id)
        if not rec or rec.status.value != "APPROVED":
            ctx.approval_request = self.approval_manager.get_request(ctx.approval_request.request_id)
            return self._ctx_result(ctx, EngineStateEnum.AWAITING_APPROVAL)
        return self._execute_and_finalize(ctx)

    def reject_and_stop(self, issue_id: str, tenant_id: str, *, rejecter_id: str, reason: str) -> EngineRunResult:
        ctx = self._runs[(tenant_id, issue_id)]
        if ctx.approval_request is None:
            raise ValueError(f"No pending approval request for {tenant_id}/{issue_id}")
        self.approval_manager.reject_request(ctx.approval_request.request_id, rejecter_id, reason)
        self._audit(AuditEventTypeEnum.APPROVAL_REJECTED, issue_id, tenant_id, rejecter_id, {"request_id": ctx.approval_request.request_id, "reason": reason})
        return self._finalize_ctx(ctx, blocked_reason=f"APPROVAL_REJECTED: {reason}", override_state=EngineStateEnum.STOPPED_REJECTED)

    def resume_paused(self, issue_id: str, tenant_id: str) -> EngineRunResult:
        ctx = self._runs[(tenant_id, issue_id)]
        self.pause_controller.resume(f"{tenant_id}:{issue_id}")
        self.pause_controller.resume(issue_id)
        return self._execute_and_finalize(ctx)

    def _execute_and_finalize(self, ctx: _RunContext) -> EngineRunResult:
        ctx.run_started_perf = time.perf_counter()
        disc_agent = self._discovery_for(ctx.tenant_id)
        lock_t0 = time.perf_counter()
        with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a3_discovery", "Refresh discovery & acquire resource locks"):
            ctx.discovery = disc_agent.discover(ctx.plan, ctx.tenant_id)
            blocked_reason, override_state = None, None
            self.issues.update(ctx.tenant_id, ctx.issue_id, state=EngineStateEnum.EXECUTING.value)
            try:
                leases = {l.resource_key: l for l in disc_agent.acquire_locks(ctx.discovery, ctx.run_id)}
            except Exception as exc:
                return self._finalize_ctx(ctx, blocked_reason=f"LOCK_ACQUISITION_FAILED: {exc}")
        lock_ms = max(0, int((time.perf_counter() - lock_t0) * 1000))
        if leases:
            self._audit(AuditEventTypeEnum.TOOL_INVOKED, ctx.issue_id, ctx.tenant_id, "a3_discovery", {
                "phase": "locks",
                "locks": [{"resource": k, "fencing_token": v.fencing_token} for k, v in leases.items()],
                "duration_ms": lock_ms,
            })

        try:
            for step, step_disc in zip(ctx.plan.steps[ctx.completed_steps:], ctx.discovery.steps[ctx.completed_steps:]):
                if self._is_killed(ctx.tenant_id, ctx.issue_id):
                    blocked_reason, override_state = "KILL_SWITCH_ENGAGED", EngineStateEnum.STOPPED_KILL_SWITCH
                    break
                if self._is_paused(ctx.tenant_id, ctx.issue_id):
                    self.issues.update(ctx.tenant_id, ctx.issue_id, state="PAUSED")
                    return self._ctx_result(ctx, EngineStateEnum.EXECUTING, blocked_reason="PAUSED_BY_OPERATOR")
                if step.execute_if and not evaluate_condition(step.execute_if, entities=ctx.entities, variables=ctx.variables):
                    res = StepExecutionResult(
                        issue_id=ctx.issue_id,
                        tenant_id=ctx.tenant_id,
                        step_number=step.step_number,
                        tool_name=step.tool_name,
                        operation=step.operation,
                        status=StepStatusEnum.SKIPPED_CONDITION,
                        idempotency_key=compute_idempotency_key(ctx.issue_id, ctx.plan.plan_hash, step.step_number),
                        message=f"Skipped: execute_if '{step.execute_if}' evaluated to False",
                    )
                    self._audit(
                        AuditEventTypeEnum.STEP_FINISHED,
                        ctx.issue_id,
                        ctx.tenant_id,
                        "a5_executor",
                        {
                            "step_number": step.step_number,
                            "title": step.title,
                            "tool": step.tool_name,
                            "operation": step.operation,
                            "status": res.status.value,
                            "execute_if": step.execute_if,
                            "message": res.message,
                            "attempts": 0,
                            "retries": 0,
                            "duration_ms": 0,
                        },
                    )
                    with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a6_verifier", f"Verify step {step.step_number}: {step.title}"):
                        ver = self.verifier.verify(ctx.plan, step, res)
                    ctx.step_results.append(res)
                    ctx.verifications.append(ver)
                    ctx.completed_steps += 1
                    self.issues.update(ctx.tenant_id, ctx.issue_id, steps_done=ctx.completed_steps)
                    continue
                if not step_disc.read_only or step.risk_level >= RiskLevelEnum.LEVEL_2_LOW_MUTATION:
                    guard = verify_pre_step_guard(ctx.sop.sop.sop_id, ctx.sop.canonical_sha256, hub_service=self.hub_client)
                    if not guard.passed:
                        blocked_reason, override_state = f"PRE_STEP_GUARD_FAILED: {guard.reason}", EngineStateEnum.STOPPED_SECURITY_BLOCKED
                        break
                try:
                    runtime_step = resolve_runtime_step_parameters(step, ctx.variables)
                except ValueError as exc:
                    res = StepExecutionResult(
                        issue_id=ctx.issue_id,
                        tenant_id=ctx.tenant_id,
                        step_number=step.step_number,
                        tool_name=step.tool_name,
                        operation=step.operation,
                        status=StepStatusEnum.BLOCKED,
                        idempotency_key=compute_idempotency_key(ctx.issue_id, ctx.plan.plan_hash, step.step_number),
                        error_code="MISSING_RUNTIME_VARIABLE",
                        message=str(exc)[:2000],
                    )
                    self._audit(
                        AuditEventTypeEnum.STEP_FINISHED,
                        ctx.issue_id,
                        ctx.tenant_id,
                        "a5_executor",
                        {
                            "step_number": step.step_number,
                            "title": step.title,
                            "tool": step.tool_name,
                            "operation": step.operation,
                            "status": res.status.value,
                            "error_code": res.error_code,
                            "message": res.message[:500],
                            "attempts": 0,
                            "retries": 0,
                            "duration_ms": 0,
                        },
                    )
                    with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a6_verifier", f"Verify step {step.step_number}: {step.title}"):
                        ver = self.verifier.verify(ctx.plan, step, res)
                    ctx.step_results.append(res)
                    ctx.verifications.append(ver)
                    ctx.completed_steps += 1
                    break
                with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a5_executor", f"Step {step.step_number}: {step.title}") as exec_span:
                    res = self.executor.execute_step(StepContext(
                        issue_id=ctx.issue_id, tenant_id=ctx.tenant_id, plan_hash=ctx.plan.plan_hash,
                        run_id=ctx.run_id, step=runtime_step, discovery=step_disc, lease=leases.get(step_disc.resource_key),
                    ))
                    if res.error_code:
                        exec_span.set_error(res.error_code)

                remaining_steps = list(ctx.plan.steps[ctx.completed_steps + 1:])
                val_t0 = time.perf_counter()
                with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "output_validator", f"Validate step {step.step_number} output") as val_span:
                    val = self.output_validator.validate_step(
                        step=runtime_step,
                        result=res,
                        remaining_steps=remaining_steps,
                        entities=ctx.entities,
                        variables=ctx.variables,
                    )
                    if val.model_name and (val.tokens_in or val.tokens_out):
                        val_span.add_tokens(val.model_name, val.tokens_in, val.tokens_out)
                    if not val.step_ok:
                        val_span.set_error("VALIDATOR_FAILED")
                val_ms = max(0, int((time.perf_counter() - val_t0) * 1000))

                if res.succeeded and not val.step_ok:
                    res = res.model_copy(update={
                        "status": StepStatusEnum.BLOCKED,
                        "error_code": "VALIDATOR_FAILED",
                        "message": val.reasoning[:500],
                    })

                if res.succeeded:
                    deterministic_vars = extract_variables_from_instruction(step.parse_instruction, res.output, ctx.variables)
                    ctx.variables = {**deterministic_vars, **val.extracted_variables}

                self._audit(
                    AuditEventTypeEnum.TOOL_INVOKED,
                    ctx.issue_id,
                    ctx.tenant_id,
                    "output_validator",
                    {
                        "step_number": step.step_number,
                        "phase": "output_validation",
                        "step_ok": val.step_ok,
                        "decision": val.decision.value,
                        "extracted_variables": val.extracted_variables,
                        "reasoning": val.reasoning,
                        "source": val.source,
                        "model_name": val.model_name,
                        "tokens_in": val.tokens_in,
                        "tokens_out": val.tokens_out,
                        "injection_detected": val.injection_detected,
                        "duration_ms": val_ms,
                    },
                )

                with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a6_verifier", f"Verify step {step.step_number}: {step.title}") as ver_span:
                    ver = self.verifier.verify(ctx.plan, runtime_step, res)
                    if ver.result and ver.result.status.value == "FAILED":
                        ver_span.set_error("VERIFICATION_FAILED")
                ctx.step_results.append(res)
                ctx.verifications.append(ver)
                ctx.completed_steps += 1
                self.issues.update(ctx.tenant_id, ctx.issue_id, steps_done=ctx.completed_steps)

                if res.status in _TERMINAL_STEP_FAILURES or val.decision == StepDecisionEnum.ESCALATE_HUMAN:
                    break

                if val.decision == StepDecisionEnum.STOP_RESOLVED and remaining_steps:
                    for rem_step in remaining_steps:
                        skip_res = StepExecutionResult(
                            issue_id=ctx.issue_id,
                            tenant_id=ctx.tenant_id,
                            step_number=rem_step.step_number,
                            tool_name=rem_step.tool_name,
                            operation=rem_step.operation,
                            status=StepStatusEnum.SKIPPED_CONDITION,
                            idempotency_key=compute_idempotency_key(ctx.issue_id, ctx.plan.plan_hash, rem_step.step_number),
                            message=f"Skipped cleanly: {val.reasoning}"[:500],
                        )
                        self._audit(
                            AuditEventTypeEnum.STEP_FINISHED,
                            ctx.issue_id,
                            ctx.tenant_id,
                            "output_validator",
                            {
                                "step_number": rem_step.step_number,
                                "title": rem_step.title,
                                "tool": rem_step.tool_name,
                                "operation": rem_step.operation,
                                "status": skip_res.status.value,
                                "execute_if": rem_step.execute_if or "STOP_RESOLVED",
                                "message": skip_res.message,
                                "attempts": 0,
                                "retries": 0,
                                "duration_ms": 0,
                            },
                        )
                        with agent_span(self.telemetry, self.tracer, ctx.tenant_id, ctx.issue_id, "a6_verifier", f"Verify step {rem_step.step_number}: {rem_step.title}"):
                            skip_ver = self.verifier.verify(ctx.plan, rem_step, skip_res)
                        ctx.step_results.append(skip_res)
                        ctx.verifications.append(skip_ver)
                        ctx.completed_steps += 1
                        self.issues.update(ctx.tenant_id, ctx.issue_id, steps_done=ctx.completed_steps)
                    break
        finally:
            self.locks.release_all(ctx.run_id)
        return self._finalize_ctx(ctx, blocked_reason=blocked_reason, override_state=override_state, record_scorecard=True)
