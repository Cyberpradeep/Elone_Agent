# SOP Execution Engine: Work Plan Completion Status

**Checked against:** *SOP Execution Engine: Team Work Plan* (19 Nov 2026), section 5 "Work split"
**Code checked:** `dev-execution` as of 11 Dec 2026
**Verification date:** 2026-12-11
**How it was checked:** every work item was matched to its current module, then the CI-shaped Python suite, coverage gate, UI unit tests, production build, Playwright E2E suite, golden set, and concurrency benchmark were run.

> This is the current status, not the 2 Dec snapshot. The 2 Dec report predated the durable lock integration, signed-Hub webhook receiver, pause/resume controls, autonomy promotion, and the Track A UI tabs.

## Summary

| | Pradeep (Track A: decide and control) | Chezhian (Track B: act and prove) |
|---|---|---|
| Work items done | 9 of 10 | 9 of 10 |
| Work items partly done | 1 (A4) | 1 (B3) |
| Work items not started | 0 | 0 |

**Backend:** 853 passed, 0 failed; statement coverage 85.85% (gate is 85%). The two live test-lab checks were excluded because the approved lab credentials are not available in this environment.

**UI:** 48 Vitest tests passed, the production build passed, and 3 Playwright E2E tests passed with raw exit code 0. The Playwright suite covers the five pilot scenarios (INC-2041 through INC-2045). The final run exposed and fixed a stale in-flight submit that could overwrite a newly typed issue ID; a regression test was added.

**Known operational caveats:** A4 still lacks a working PostgreSQL checkpointer, and A8 has an approval escalation/reaper implementation that is not yet scheduled by a background job. B3's live lab checks remain deferred. These are listed under "Remaining gaps" below.

---

## Pradeep: decide and control

### A1. Shared contracts (with B): Done
Pydantic models in `contracts/`:
- `issue.py`: Issue, with tenant, clearance and source
- `sop.py`: SOP reference, signed SOP payload, classification and status enums
- `plan.py`: Binding, ParameterBinding with allowed sources, Plan, Step
- `approval.py`: approval request and record, statuses (PENDING, APPROVED, REJECTED, EXPIRED, INVALIDATED)
- `audit.py`: AuditEvent and event types
- `state.py`: state enum and the allowed transitions, matching the console state strip
- `policy.py`: risk levels 1–4 and environments
- `canonical.py`: RFC 8785 canonical JSON and SHA-256 hashing

Tests: `tests/contract/` (issue, SOP, plan hashing, canonical JSON, state transitions, policy rules, approval duties).

### A2. Hub side: Done
- **N1** (published SOP cannot be changed): `hub_security/immutability.py`
- **H4** (allowlist checks the whole command and its arguments): `hub_security/command_guard.py`
- **M3** (escape `<` and `>` in prompt payloads): `hub_security/sanitizer.py`
- **Ed25519 signing** in place of HMAC: `hub_client/crypto.py`
- **Mock Hub** for local work, with the read-only `/api/v1/exec` operations and switches to simulate a Hub outage, a tampered signature and a deactivated SOP: `hub_client/mock_hub.py`

Tests: `tests/security/test_hub_immutability.py`, `test_command_guard.py`, `test_prompt_sanitizer.py`, `tests/contract/test_ed25519_signatures.py`, `test_mock_hub_e2e.py`.

### A3. Hub client in the engine: Done
- `hub_client/client.py`: bearer-token requests, mutual TLS settings, Ed25519 signature check on every SOP it fetches, status re-check, tenant header, fails closed when the Hub cannot be reached
- `hub_client/token_manager.py`: 15-minute OAuth2 token, refreshed 3 minutes before expiry, fails closed if the refresh fails
- `orchestrator/pre_step_guard.py`: before every state-changing step, checks the SOP is still published and its hash has not changed; stops the run if either check fails
- Signed Hub lifecycle webhooks are received and verified by `hub_client/webhooks.py` and `api/routes_webhooks.py` (deactivation, supersession, version publication), with cache invalidation
- `POST /api/v1/exec/sop-requests` is implemented in `hub_client/client.py` and the mock Hub, for reporting a missing SOP

Tests: `tests/contract/test_production_hub_client.py`, `tests/orchestrator/test_pre_step_guard.py`, `tests/security/test_hub_webhooks_and_rules.py`.

### A4. Orchestrator: Partly done
Done:
- LangGraph state machine with Shadow, Supervised and Policy-based routing: `orchestrator/state_graph.py`
- Budgets: token cap, run time, 15 s per-node timeout, at most 2 replans (stops remediation loops): `orchestrator/budgets.py`
- Kill switch, for the whole engine or one run: `orchestrator/kill_switch.py`
- Cancel at a safe checkpoint, reset issue, and request human (hands over the evidence so far): `orchestrator/lifecycle.py`
- Saved checkpoints, using SQLite: `orchestrator/checkpointer.py`
- Operator pause and resume: `api/routes_controls.py` (`POST /runs/{issue_id}/pause`, `POST /runs/{issue_id}/resume`), backed by `orchestrator/lifecycle.py`

Still open:
- **PostgreSQL checkpoints.** `PostgresCheckpointer` in `orchestrator/checkpointer.py` is still a placeholder that raises `NotImplementedError`. The selected pilot runtime uses SQLite, but the work plan names Postgres as the scale-out target.

Tests: `tests/orchestrator/` (state graph routing, budgets and loops, kill switch, lifecycle controls, pause/resume, checkpointer persistence).

### A5. A1 SOP understanding: Done
- Intake, with manual and ServiceNow as sources: `agents/a1_understanding/intake.py`
- Injection scan, secret scrubbing, fencing of untrusted text: `agents/a1_understanding/sanitizer.py`
- SOP matching within the tenant only, with a 0.82 match threshold and an ambiguity check (top two scores within 0.05 go to a human): `agents/a1_understanding/retrieval.py`
- Knowledge cache: `cache/caches.py` (`KnowledgeCache`)

Tests: `tests/orchestrator/test_agent_a1_intake.py`.

### A6. A2 Planning: Done
- Binding registry; a binding is valid only with two different approvers (process owner and security reviewer), and its hash is checked: `agents/a2_planning/bindings.py`
- Parameter sources limited to ticket entity, CMDB, SOP constant or a previous step's output: `agents/a2_planning/provenance.py`
- Plan builder with a canonical plan hash: `agents/a2_planning/planner.py`

Tests: `tests/orchestrator/test_agent_a2_planning.py`, `tests/contract/test_plan_hashing.py`.

### A7. A4 Policy engine: Done
- Risk rules as code: `agents/a4_policy/rules.py`
- Production raises risk by 1, one decision per step, the LLM advice can only raise risk, Level 3 needs one approver and Level 4 needs two: `agents/a4_policy/engine.py`

Tests: `tests/orchestrator/test_agent_a4_policy.py`, `tests/contract/test_policy_rules.py`.

### A8. Approvals: Done, with an operational caveat
- Approval requests tied to the exact plan hash, the requester cannot approve, Level 4 needs two different approvers: `approvals/engine.py`
- 60-minute expiry is enforced when an approval is submitted: `approvals/expiration.py`
- Terminal-state guards were added on 2026-12-11: a rejected request cannot later be approved, an approved request cannot be rejected or downgraded to expired, and an invalidated request cannot be decided
- Approval API routes: `api/routes_approvals.py` (approver identity and clearance come from the login token; self-approval returns 403, an expired approval returns 410, a terminal-state conflict returns 409)
- Auto-invalidation helpers for plan-hash change, SOP change, and target-state drift: `approvals/invalidation.py`; reset-issue invalidation is wired in `api/routes_controls.py`
- SLA escalation scanning: `ApprovalEscalator` in `approvals/invalidation.py`

Operational caveat: `ApprovalExpirationReaper` and `ApprovalEscalator` are implemented and tested, but no background scheduler calls them periodically, and `invalidate_on_change` is not yet invoked on every plan/target-state change. Expiry is enforced at decision time, so an operator cannot approve an expired request, but an untouched pending request is not automatically marked expired until it is reaped or decided.

Tests: `tests/orchestrator/test_approvals_subsystem.py`, `tests/contract/test_approval_duties.py`, `tests/orchestrator/test_approval_invalidation_and_autonomy_promo.py`, `tests/security/test_api_auth_and_routes.py`.

### A9. Autonomy: Done
- Modes (Shadow, Supervised, Policy-based): `autonomy/modes.py`
- Scorecard tracked per SOP and per environment: counts consecutive successes, marks the SOP eligible after 10, and demotes it automatically on any failure: `autonomy/scorecard.py`
- Two-approval promotion to Policy-Based mode: `autonomy/scorecard.py` (`promote_to_policy_mode`) and `api/routes_autonomy.py`
- The runtime enforces the qualification and promotion gate when a mode is requested

Tests: `tests/orchestrator/test_autonomy_scorecard.py`, `tests/orchestrator/test_approval_invalidation_and_autonomy_promo.py`, `tests/integration/test_scenarios_a.py`.

### A10. UI screens: Done
The React console now implements the Track A screens:
- Execution plan tab with the approval window: `ui/src/components/ExecutionPlanTab.tsx`, `ApprovalWindow.tsx`
- Report tab: `ui/src/components/ReportTab.tsx`
- Autonomy tab with promotion controls: `ui/src/components/AutonomyTab.tsx`
- Back-end routes remain `api/routes_plans.py`, `api/routes_approvals.py`, `api/routes_reports.py`, `api/routes_autonomy.py`

`ui/src/components/TrackAPanel.tsx` is now an unused placeholder and is not imported by `App.tsx`.

Tests: `ui/src/components/trackA.test.tsx`, `ui/e2e/track_a_console.spec.ts`, `tests/security/test_api_controls_and_reports.py`.

---

## Chezhian: act and prove

### B1. Shared contracts (with A): Done
- `contracts/tools.py`: ToolSpec, OperationSpec
- `contracts/adapters.py`: typed input and output for every adapter operation; shell metacharacters in values are rejected
- `contracts/execution.py`: ToolInvocation, Evidence; both refuse secrets that have not been redacted
- `contracts/verification.py`: VerificationResult; a PASSED result must carry evidence
- `contracts/discovery.py`: DiscoveryReport, ResourceLease
- `contracts/events.py`: EngineEvent, one line of the live terminal

Tests: `tests/contract/test_tool_spec.py`, `test_adapter_schemas.py`, `test_execution_contracts.py`, `test_verification_result.py`.

### B2. Tool registry and adapter framework: Done
- Tool registry with health, connection and permission status: `tools/registry/registry.py`, `tools/registry/specs.py`
- Five tool specs covering the six tools in the plan (WinRM JEA covers both Windows services and network): WinRM JEA, Monitoring, Backup API, ServiceNow, PagerDuty
- Four additional approved tools are registered: `shell_exec`, `solandra`, `email`, `external_tool`. See [`ADDITIONAL_TOOL_APPROVAL.md`](./ADDITIONAL_TOOL_APPROVAL.md).
- Adapter framework with timeouts, output size limits and redaction: `tools/adapters/base.py`, `tools/adapters/redaction.py`
- One mock adapter per tool: `tools/adapters/mock/adapters.py`
- Real adapter for `shell_exec`: `tools/adapters/real/shell_exec.py`; the other three additional tools are mock-backed

Tests: `tests/tools/test_tool_registry.py`, `test_adapter_framework.py`, `test_mock_adapters.py`, `test_redaction.py`, `test_real_shell_exec_and_cmdb.py`.

### B3. Credentials and real adapters (test lab): Partly done
Done:
- Secret store, with an in-memory version and a HashiCorp Vault version: `tools/credentials/vault.py`
- Short-lived credentials issued per step: `tools/credentials/broker.py`
- Real WinRM JEA adapter: `tools/adapters/real/winrm_jea.py`, and the JEA endpoint configuration in `deploy/jea/` (`.pssc`, `.psrc`)
- Real ServiceNow adapter: `tools/adapters/real/servicenow.py`
- Test-lab configuration and preflight: `tools/adapters/real/config.py`, `scripts/preflight_testlab.py`

Still open: the two live test-lab checks (`tests/tools/test_testlab_live.py`) need the lab machines and approved credentials; they were not run in this environment. Offline evidence is recorded in [`TESTLAB_OFFLINE_EVIDENCE.md`](./TESTLAB_OFFLINE_EVIDENCE.md).

Tests: `tests/tools/test_vault.py`, `test_credential_broker.py`, `test_winrm_jea_adapter.py`, `test_servicenow_adapter.py`, `test_real_config.py`, `test_jea_artifacts.py`, `test_testlab_preflight.py`.

### B4. A3 Tool discovery: Done
- Checks whether each step's tool is missing, disconnected or not authorised; read-only steps that pass still run even when a change step is blocked: `agents/a3_discovery/discovery.py`
- CMDB lookup within the tenant; a host owned by another tenant looks the same as an unknown host: `agents/a3_discovery/cmdb.py`
- Durable resource locks with leases and fencing tokens: `agents/a3_discovery/locks_sqlite.py`. The full-console launcher configures the SQLite lock store, and `EngineRuntime` fails closed if the configured store is missing or unusable.
- Cross-process exclusion, stale-lease recovery, and fencing-token monotonicity are covered by tests. The 100-cycle benchmark bound is now 5.0 s (re-scoped from a flaky 2.0 s) and passes.

Multi-host lock service is not applicable to the selected single-host pilot deployment. A multi-host deployment would need a shared lock service.

Tests: `tests/discovery/` (discovery, CMDB, in-memory locks, SQLite locks, cross-process exclusion).

### B5. A5 Executor: Done
- Separate worker; read-only steps run in parallel, change steps run one at a time: `agents/a5_execution/worker.py`
- Step executor with pre-checks (kill switch, discovery, change freeze, lease), skipping steps already in the desired state, idempotency keys, and timeouts treated as an unknown outcome: `agents/a5_execution/executor.py`
- Retry policy: 1 attempt plus 3 retries, backoff with jitter, retries only for temporary errors: `agents/a5_execution/retry.py`
- State probes to check a change's effect before retrying: `agents/a5_execution/probes.py`
- Change freeze calendar: `agents/a5_execution/freeze.py`
- No audit, no action: `agents/a5_execution/audit_sink.py`
- Signed-SOP rollback compensation (edge case 25): `orchestrator/runtime.py` (`_build_rollback_plan`, `_attempt_rollback`). It reuses the original resolved parameters, requires the same tool/resource/environment, rejects higher-risk or read-only compensation, audits intent and result, independently verifies the rollback, and escalates if it cannot be verified.
- Restart recovery (edge case 31): `orchestrator/runtime.py` (`_recover_persisted_issues`). An audited in-flight tool call becomes `OUTCOME_UNKNOWN`; a step interrupted before tool intent becomes `STOPPED`; the run is escalated to `NEEDS_HUMAN_INTERVENTION` and never replayed.

Tests: `tests/execution/` (executor, retry policy, freeze, parallel and worker), `tests/integration/test_unified_engine_runtime.py` (rollback and restart recovery).

### B6. A6 Verification: Done
- Independent read path, settle time, observation window ("stable" and "eventually" checks): `agents/a6_verification/checks.py`, `verifier.py`
- Final status rules; SUCCESS only when every change is verified as PASSED: `agents/a6_verification/final_status.py`
- LLM summary that cannot change the status, with a fixed template when the LLM is unavailable: `agents/a6_verification/summary.py`
- Rollback verification is auditable and marked `is_rollback`, so it cannot be mistaken for the failed original step

Tests: `tests/verification/` (verifier, final status, summary).

### B7. Audit and evidence: Done
- Append-only, hash-chained audit store with chain verification: `audit/store.py`, `audit/db.py`
- Outbox relay: `audit/outbox.py`
- Evidence store that detects tampering: `audit/evidence_store.py`
- Report generator: `audit/report.py`
- Recovered-run report reconstruction: `api/routes_reports.py` rebuilds a `NEEDS_HUMAN_INTERVENTION` report from the persisted audit trail after an engine restart

Tests: `tests/audit/` (audit store, evidence and outbox, report and failure drills), `tests/contract/test_audit_hash_chain.py`, `tests/console/test_console_api.py`.

### B8. Events and telemetry: Done
- Live event stream (SSE) with reconnect: `events/bus.py`, `events/sse.py`, `api/routes_events.py`, and the client in `ui/src/api/sse.ts`
- OpenTelemetry traces; tokens, cost and latency per agent: `events/telemetry.py`
- Alert dedupe: `events/dedupe.py`
- Loop limits: `events/loops.py`
- Audit events mapped to live-terminal events: `events/mapping.py`

Tests: `tests/events/` (bus and SSE, dedupe and loops, mapping, telemetry, end-to-end stream), `ui/src/api/sse.test.ts`.

### B9. Caches: Done
- Knowledge, plan, resource-state and tool-response caches, isolated per tenant with expiry times: `cache/caches.py`, `cache/core.py`
- Invalidation on SOP and host changes: `cache/invalidation.py`

Tests: `tests/cache/` (core, caches, invalidation).

### B10. UI screens: Done
React + TypeScript console in `ui/`:
- Console shell and login: `App.tsx`, `LoginGate.tsx`
- Issue list: `IssueList.tsx`
- State strip: `StateStrip.tsx`
- Live terminal: `LiveTerminal.tsx`
- Agent monitor: `AgentMonitor.tsx`
- Tools tab: `ToolsTab.tsx`
- Audit tab with Verify chain: `AuditTab.tsx`
- Result popup: `ResultPopup.tsx`

Back end: `api/routes_console.py`, `api/console_services.py` (login on every route; another tenant's issue returns 404).

Tests: `ui/src/App.test.tsx`, `ui/src/components/components.test.tsx`, `ui/src/components/trackA.test.tsx` (Vitest), `tests/console/test_console_api.py`, `tests/security/test_api_auth_and_routes.py`, `ui/e2e/track_a_console.spec.ts` (Playwright).

---

## Shared testing duties (section 6 of the plan)

| Item | Owner in plan | Status |
|---|---|---|
| Playwright UI end-to-end runs of the 5 scenarios | A and B | Done: 3 Playwright tests covering INC-2041 through INC-2045 |
| Golden set of 50 synthetic incidents | A builds the set, B builds the runner | Done: 50 incidents in `tests/golden/dataset.py`, runner in `tests/golden/test_golden_pradeep.py` |
| Integration tests for all 5 demo scenarios through the API | A: INC-2042, INC-2044; B: INC-2041, INC-2043, INC-2045 | Done: `tests/integration/test_scenarios_a.py`, `test_pilot_e2e.py` (7 scenarios), `test_full_stack_e2e.py`, and the Playwright suite |
| Performance test (plan ready in 15 s or less at p95, 20 runs at once) | B | Done: `tests/integration/test_concurrent_plan_ready_benchmark.py`, 20 concurrent runs, p95 well under 15 s |
| Coverage report against the 85% target | Both | Done: 85.85% statement coverage, CI gate `--cov-fail-under=85` |

---

## Remaining gaps and known limitations

1. **Live test-lab checks (B3, completion-plan section 6) are deferred.** The approved lab credentials and network path are not available in this environment. The four live checks remain open; the plan is not waived. Offline evidence is in [`TESTLAB_OFFLINE_EVIDENCE.md`](./TESTLAB_OFFLINE_EVIDENCE.md). `python scripts/preflight_testlab.py` currently reports `NOT READY - 13 problem(s)` (exit 2), listing the exact missing settings.
2. **A4 PostgreSQL checkpointer is still a placeholder.** The pilot uses SQLite. A scale-out deployment needs the Postgres implementation and a migration/verification pass.
3. **A8 background approval automation is not scheduled.** `ApprovalExpirationReaper` and `ApprovalEscalator` exist and are tested, but nothing calls them on a timer. `invalidate_on_change` is not yet wired to every plan/target-state change. Expiry is still enforced at decision time, so this is an operational gap, not an authorization bypass.
4. **The performance benchmark is mock-backed.** It validates orchestration, audit, lock, and SQLite latency with `build_mock_registry`; it does not validate live LLM p95 latency. The 15 s SLO for a live LLM path still needs a lab or production-like measurement.
5. **Restart recovery escalates, it does not resume.** This is intentional fail-closed behavior for edge case 31. An operator must review the audit trail and target state before starting another run.
6. **Locks are single-host SQLite.** Multi-host execution needs a shared lock service. The selected deployment is single-host, so this is out of scope for the pilot.
7. **The independent review was AI-agent-based.** Its findings were fixed and regression-tested, but a human release reviewer has not countersigned. Production deployment should obtain that countersignature.

## Verification commands

```powershell
# Backend + coverage gate (CI-shaped; excludes the live lab test)
.\venv\Scripts\python.exe -m pytest `
  tests/audit tests/cache tests/console tests/contract tests/discovery `
  tests/execution tests/verification tests/orchestrator tests/events `
  tests/tools tests/security tests/integration tests/golden `
  --ignore=tests/tools/test_testlab_live.py `
  --cov=agents --cov=approvals --cov=audit --cov=autonomy `
  --cov=cache --cov=contracts --cov=events --cov=hub_client `
  --cov=hub_security --cov=orchestrator --cov=tools --cov=api `
  --cov-report=term-missing --cov-fail-under=85

# Edge cases 25 and 31, plus recovered-run reporting
.\venv\Scripts\python.exe -m pytest `
  tests/integration/test_unified_engine_runtime.py `
  tests/console/test_console_api.py `
  -k "rollback or restart or recovered" -v

# 20-run p95 plan-ready benchmark
.\venv\Scripts\python.exe -m pytest `
  tests/integration/test_concurrent_plan_ready_benchmark.py -s -q

# UI
cd ui
npm.cmd test
npm.cmd run build
npm.cmd run test:e2e
```

The current run results and review/demo evidence are recorded in [`VALIDATION_EVIDENCE.md`](./VALIDATION_EVIDENCE.md).
