# Validation, Review, and Demo Evidence

**Date:** 2026-12-11
**Code:** `dev-execution` working tree (uncommitted closure changes for B4, edge cases 25/31, and sign-off)
**Environment:** Windows (build 10.0.22631), Python 3.11.1, Node.js 24.19.0, SQLite 3.39.4

This record supports section 7 of [`CHEZHIAN_COMPLETION_PLAN.md`](./CHEZHIAN_COMPLETION_PLAN.md). It does not replace the deferred live test-lab checks in section 6.

## 1. Backend CI gate

Command (same selection and coverage gate as `.github/workflows/ci.yml`, with the live lab module excluded):

```powershell
.\venv\Scripts\python.exe -m pytest `
  tests/audit tests/cache tests/console tests/contract tests/discovery `
  tests/execution tests/verification tests/orchestrator tests/events `
  tests/tools tests/security tests/integration tests/golden `
  --ignore=tests/tools/test_testlab_live.py `
  --cov=agents --cov=approvals --cov=audit --cov=autonomy `
  --cov=cache --cov=contracts --cov=events --cov=hub_client `
  --cov=hub_security --cov=orchestrator --cov=tools --cov=api `
  --cov-report=term-missing --cov-fail-under=85
```

Result:

- **853 passed, 0 failed**
- **85.85%** total statement coverage
- Coverage gate `--cov-fail-under=85`: passed
- Exit code: `0`

The 100-cycle SQLite lock benchmark was re-scoped from 2.0 s to 5.0 s because the old bound measured host load as much as lock behaviour. Five focused runs measured 0.28–0.47 s. The fencing-token and durability assertions are unchanged.

## 2. UI unit tests, build, and Playwright E2E

Commands:

```powershell
cd ui
npm.cmd test
npm.cmd run build
npm.cmd run test:e2e
```

Result:

- Vitest: **48 passed** (4 test files)
- Production build: `tsc --noEmit && vite build` passed
- Playwright: **3 passed**, raw exit code `0`
- Playwright coverage: the five pilot scenarios (INC-2041 through INC-2045), the dual-operator approval lifecycle, report and audit-chain checks, autonomy promotion, prompt-injection block, DNS, backup, and PROD L4 dual approval

The first Playwright run exposed a real UI race: when a ticket submit was still in flight, its completion handler overwrote an issue ID and description the operator had already typed for the next ticket. The fourth scenario therefore submitted INC-2043 as INC-2046 and timed out waiting for INC-2043. `RunControls.tsx` now clears or advances the fields only if their current value still matches the submitted value, and `ui/src/components/trackA.test.tsx` has a regression test that holds the request open, edits both fields, then resolves the request. The previously failing Playwright test now passes, and the full suite passes with the new test.

## 3. Edge cases 25 and 31

Edge case 25 (rollback failure) is covered by:

- `test_signed_sop_rollback_restores_state_and_stops_plan` — compensation executes once, is independently verified, and the run is still `FAILED`
- `test_rollback_failure_escalates_and_does_not_run_later_steps` — failed compensation leaves the step `OUTCOME_UNKNOWN`, preserves both error codes in audit, stops later steps, and escalates to `NEEDS_HUMAN_INTERVENTION`
- `test_rollback_intent_audit_failure_prevents_compensating_call` — if the rollback intent cannot be audited, the compensating call is not made

Edge case 31 (worker/engine crash) is covered by:

- `test_engine_restart_marks_in_flight_step_unknown_and_restores_issue` — the in-flight tool call becomes `OUTCOME_UNKNOWN`, the run is escalated, the audit chain stays valid, startup recovery is idempotent, and no tool call is replayed
- `test_recovered_run_report_preserves_human_intervention_status` — the report endpoint reconstructs `NEEDS_HUMAN_INTERVENTION` from the audit trail without duplicating the recovery event

Command:

```powershell
.\venv\Scripts\python.exe -m pytest `
  tests/integration/test_unified_engine_runtime.py `
  tests/console/test_console_api.py `
  -k "rollback or restart or recovered" -v
```

Result: **5 passed, 30 deselected** — the three rollback tests, the restart-recovery test, and the recovered-report test.

## 4. Performance benchmark

`tests/integration/test_concurrent_plan_ready_benchmark.py` runs 20 concurrent supervised plans with SQLite audit and resource-lock stores. It asserts nearest-rank p95 plan-ready latency is at most 15 s and verifies phase events, contiguous sequences, unique event IDs, hash chains, and discovery for all 20 runs.

Command:

```powershell
.\venv\Scripts\python.exe -m pytest tests/integration/test_concurrent_plan_ready_benchmark.py -s -q
```

Recorded result from the final benchmark run (Windows build 10.0.22631, Python 3.11.1, SQLite 3.39.4):

- 20 concurrent runs
- p95 plan-ready latency: **0.079649 s**
- maximum: **0.080016 s**

This benchmark uses the mock registry and no LLM classifiers, so it validates orchestration, audit, lock, and SQLite latency, not live LLM latency. The live-LLM 15 s SLO remains a lab/production-like measurement.

## 5. Code review

**Review type:** independent read-only review by a separate review agent session.
**Scope:** uncommitted changes for durable SQLite locks, signed-SOP rollback, engine-restart recovery, recovered-run reports, the approval lifecycle, and related tests.
**Verdict:** no critical or high-severity issues remained after the fixes below. The review found real terminal-state holes in the approval lifecycle.

Findings and resolution:

| Finding | Severity | Resolution |
|---|---|---|
| A `REJECTED` approval could later be approved, resurrecting a denied request | High | Added `APPROVAL_ALREADY_REJECTED` terminal guard and a regression test |
| An `APPROVED` request could be overwritten by a rejection | High | Added `APPROVAL_ALREADY_APPROVED` terminal guard and a regression test |
| An `APPROVED` request could be downgraded to `EXPIRED` after the TTL passed | High | Terminal checks now run before the TTL check; regression test asserts the approval remains valid |
| An `INVALIDATED` request could still be approved or rejected | Medium | Added `APPROVAL_INVALIDATED` guards on both paths and a regression test |
| Rejection API did not map terminal-state conflicts to an HTTP error | Medium | `/plans/{issue_id}/reject` now returns 409 for `ApprovalError` and 410 for expiry |

Focused regression run: `tests/orchestrator/test_approvals_subsystem.py` and `tests/security/test_api_auth_and_routes.py` — **25 passed**.

Review limitations: this was an agent review, not a human countersignature. The technical findings were fixed and tested; an external release reviewer should countersign before production deployment.

## 6. Demo and end-to-end evidence

The demo path is covered at three levels:

1. **Pilot scenarios** — `tests/integration/test_pilot_e2e.py` runs 7 scenarios: Shadow mode, Supervised approval, Supervised rejection, Policy-based selective autonomy, pre-step Hub guard, emergency kill switch, and demo reset.
2. **Full-stack lifecycle** — `tests/integration/test_full_stack_e2e.py` runs `scripts/run_e2e_full_stack_verification.py` across intake, planning, policy, autonomy, orchestration, API auth, approvals, Hub pre-step guard, execution, verification, and scorecard progression.
3. **Browser E2E** — `ui/e2e/track_a_console.spec.ts` covers the five pilot incidents through the real console, including the approval lifecycle and the audit/report tabs.

All three passed in the runs above.

## 7. Residual risk and deferred evidence

- **Live test-lab checks are deferred** (completion-plan section 6): the approved Vault, WinRM JEA, ServiceNow, and network credentials are not available in this environment. Current preflight status is `NOT READY - 13 problem(s)` with exit code 2, listing the missing Vault, JEA, ServiceNow, and smoke-target settings. Offline evidence is in [`TESTLAB_OFFLINE_EVIDENCE.md`](./TESTLAB_OFFLINE_EVIDENCE.md); the four live checkboxes remain open. The offline artifact/preflight tests pass (12 passed).
- **A4 Postgres checkpointer** is still a placeholder; the pilot uses SQLite.
- **A8 reaper/escalator** are implemented and tested but not scheduled by a background job; expiry is enforced at decision time.
- **UI/review countersignature** is still a human process step; this document records the technical evidence, not a production authorization.

Final sign-off is therefore **conditional on section 6**, as stated in the completion plan, and production deployment should also obtain the outstanding human review countersignature.
