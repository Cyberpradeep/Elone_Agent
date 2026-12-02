# SOP Execution Engine: Work Plan Completion Status

**Checked against:** *SOP Execution Engine: Team Work Plan* (19 Nov 2026), section 5 "Work split"
**Code checked:** `dev-execution/` as of 2 Dec 2026
**How it was checked:** each work item was matched to its module in the repo, and the Python test suite was run.

> The repo has no commits yet, so who wrote what cannot be read from git history. Each item is credited to the person the work plan assigns it to.

## Summary

| | Pradeep (Track A: decide and control) | Chezhian (Track B: act and prove) |
|---|---|---|
| Work items done | 6 of 10 | 9 of 10 |
| Work items partly done | 4 (A3, A4, A9, A10) | 1 (B3) |
| Work items not started | 0 | 0 |

**Test run:** 734 passed, 7 failed (`pytest`, live test-lab test skipped). All 7 failures are in the older pipeline tests (`tests/test_intake.py`, `tests/test_e2e_graph.py`, `tests/test_planner.py`). They fail because `GROQ_API_KEY` is not set. They are not tests for any work-plan module. All tests for the A1–A10 and B1–B10 modules pass.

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
- **Mock Hub** for local work, with the read-only `/api/v1/exec` operations (list SOPs, get version, get status, signing keys) and switches to simulate a Hub outage, a tampered signature and a deactivated SOP: `hub_client/mock_hub.py`

Tests: `tests/security/test_hub_immutability.py`, `test_command_guard.py`, `test_prompt_sanitizer.py`, `tests/contract/test_ed25519_signatures.py`, `test_mock_hub_e2e.py`.

### A3. Hub client in the engine: Partly done
Done:
- `hub_client/client.py`: bearer-token requests, mutual TLS settings, Ed25519 signature check on every SOP it fetches, status re-check, tenant header, fails closed when the Hub cannot be reached
- `hub_client/token_manager.py`: 15-minute OAuth2 token, refreshed 3 minutes before expiry, fails closed if the refresh fails
- `orchestrator/pre_step_guard.py`: before every state-changing step, checks the SOP is still published and its hash has not changed; stops the run if either check fails

Not yet in the code:
- **Webhook receiver** for signed `sop.deactivated` / `sop.superseded` / `sop.version_published` events. The cache can already be cleared on these events (`cache/invalidation.py`), but nothing receives or checks the signed webhook yet.
- `POST /api/v1/exec/sop-requests` (reporting a missing SOP)

Tests: `tests/contract/test_production_hub_client.py`, `tests/orchestrator/test_pre_step_guard.py`.

### A4. Orchestrator: Partly done
Done:
- LangGraph state machine with Shadow, Supervised and Policy-based routing: `orchestrator/state_graph.py`
- Budgets: token cap, run time, 15 s per-node timeout, at most 2 replans (stops remediation loops): `orchestrator/budgets.py`
- Kill switch, for the whole engine or one run: `orchestrator/kill_switch.py`
- Cancel at a safe checkpoint, reset issue, and request human (hands over the evidence so far): `orchestrator/lifecycle.py`
- Saved checkpoints, using SQLite: `orchestrator/checkpointer.py`

Not yet in the code:
- **Postgres checkpoints.** `PostgresCheckpointer` is a placeholder that raises `NotImplementedError`. The plan asks for Postgres.
- **Pause / Resume** as an operator control. The graph pauses for approval, but there is no general pause or resume command.

Tests: `tests/orchestrator/` (state graph routing, budgets and loops, kill switch, lifecycle controls, checkpointer persistence).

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

### A8. Approvals: Done
- Approval requests tied to the exact plan hash, the requester cannot approve, Level 4 needs two different approvers: `approvals/engine.py`
- 60-minute expiry: `approvals/expiration.py`
- API routes: `api/routes_approvals.py` (approver identity and clearance come from the login token; self-approval returns 403, an expired approval returns 410)

Not yet confirmed: escalation of an unanswered approval, and cancelling an approval when the plan or the target's state changes. Neither appears in `approvals/`. The `INVALIDATED` status exists in the contract but is not set anywhere yet.

Tests: `tests/orchestrator/test_approvals_subsystem.py`, `tests/contract/test_approval_duties.py`.

### A9. Autonomy: Partly done
Done:
- Modes (Shadow, Supervised, Policy-based): `autonomy/modes.py`
- Scorecard: counts consecutive successes, marks the SOP eligible after 10, and demotes it automatically on any failure: `autonomy/scorecard.py`

Not yet in the code:
- **Promotion with two approvals.** No promotion step was found.
- Modes are set per SOP but not per environment.

Tests: `tests/orchestrator/test_autonomy_scorecard.py`.

### A10. UI screens: Partly done
Done (back end):
- Read-only plan routes: `api/routes_plans.py`
- Approval routes: `api/routes_approvals.py`
- Login on every route: `api/auth.py`

Not yet in the code (front end): **Execution plan tab, approval window, Autonomy tab and Report tab.** In the React console these four tabs show a placeholder, `ui/src/components/TrackAPanel.tsx`. The report data itself exists (`audit/report.py`, built under B7).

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
- Adapter framework with timeouts, output size limits and redaction: `tools/adapters/base.py`, `tools/adapters/redaction.py`
- One mock adapter per tool: `tools/adapters/mock/adapters.py`

Tests: `tests/tools/test_tool_registry.py`, `test_adapter_framework.py`, `test_mock_adapters.py`, `test_redaction.py`.

### B3. Credentials and real adapters (test lab): Partly done
Done:
- Secret store, with an in-memory version and a HashiCorp Vault version: `tools/credentials/vault.py`
- Short-lived credentials issued per step: `tools/credentials/broker.py`
- Real WinRM JEA adapter: `tools/adapters/real/winrm_jea.py`, and the JEA endpoint configuration in `deploy/jea/` (`.pssc`, `.psrc`)
- Real ServiceNow adapter: `tools/adapters/real/servicenow.py`
- Test-lab configuration: `tools/adapters/real/config.py`

Still open: the live test-lab check (`tests/tools/test_testlab_live.py`) needs the lab machines and was not run here.

Tests: `tests/tools/test_vault.py`, `test_credential_broker.py`, `test_winrm_jea_adapter.py`, `test_servicenow_adapter.py`, `test_real_config.py`.

### B4. A3 Tool discovery: Done
- Checks whether each step's tool is missing, disconnected or not authorised; read-only steps that pass still run even when a change step is blocked: `agents/a3_discovery/discovery.py`
- CMDB lookup within the tenant; a host owned by another tenant looks the same as an unknown host: `agents/a3_discovery/cmdb.py`
- Resource locks with leases and fencing tokens: `agents/a3_discovery/locks.py`. This version is in-memory and serves one engine process; the code notes it must move to Redis or Postgres before running more than one worker.

Tests: `tests/discovery/` (discovery, CMDB, locks).

### B5. A5 Executor: Done
- Separate worker; read-only steps run in parallel, change steps run one at a time: `agents/a5_execution/worker.py`
- Step executor with pre-checks (kill switch, discovery, change freeze, lease), skipping steps already in the desired state, idempotency keys, and timeouts treated as an unknown outcome: `agents/a5_execution/executor.py`
- Retry policy: 1 attempt plus 3 retries, backoff with jitter, retries only for temporary errors: `agents/a5_execution/retry.py`
- State probes to check a change's effect before retrying: `agents/a5_execution/probes.py`
- Change freeze calendar: `agents/a5_execution/freeze.py`
- No audit, no action: `agents/a5_execution/audit_sink.py`
- No LLM inside the executor

Tests: `tests/execution/` (executor, retry policy, freeze, parallel and worker).

### B6. A6 Verification: Done
- Independent read path, settle time, observation window ("stable" and "eventually" checks): `agents/a6_verification/checks.py`, `verifier.py`
- Final status rules; SUCCESS only when every change is verified as PASSED: `agents/a6_verification/final_status.py`
- LLM summary that cannot change the status, with a fixed template when the LLM is unavailable: `agents/a6_verification/summary.py`

Tests: `tests/verification/` (verifier, final status, summary).

### B7. Audit and evidence: Done
- Append-only, hash-chained audit store with chain verification: `audit/store.py`, `audit/db.py`
- Outbox relay: `audit/outbox.py`
- Evidence store that detects tampering: `audit/evidence_store.py`
- Report generator: `audit/report.py`

Tests: `tests/audit/` (audit store, evidence and outbox, report and failure drills), `tests/contract/test_audit_hash_chain.py`.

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

Tests: `ui/src/App.test.tsx`, `ui/src/components/components.test.tsx` (Vitest), `tests/console/test_console_api.py`, `tests/security/test_api_auth_and_routes.py`.

---

## Shared testing duties (section 6 of the plan) not yet started

| Item | Owner in plan | Status |
|---|---|---|
| Playwright UI end-to-end runs of the 5 scenarios | A and B | Not found (unit tests use Vitest only) |
| Golden set of 50 synthetic incidents | A builds the set, B builds the runner | Not found |
| Integration tests for all 5 demo scenarios through the API | A: INC-2042, INC-2044; B: INC-2041, INC-2043, INC-2045 | Not complete: `tests/integration/test_pilot_e2e.py` (40 lines) and `test_full_stack_e2e.py` (10 lines) are small |
| Performance test (plan ready in 15 s or less at p95, 20 runs at once) | B | Not found |
| Coverage report against the 85% target | Both | Not measured |
