"""Run the SOP Execution Console locally against the five demo scenarios.

Plays INC-2041 to INC-2045 through the real Track B pipeline (discovery,
executor, verifier, final status, durable audit, outbox, live events,
telemetry) using mock tools and synthetic data, and serves the API plus the
built console.

    cd ui && npm run build && cd ..
    venv\\Scripts\\python scripts\\run_console_demo.py

Then open http://127.0.0.1:8100 and paste the printed token.

Demo limits (stated in the console too):
- The approval gate, plan builder and state machine belong to Track A. The
  demo builds plans directly and moves issue states itself; it does not
  approve anything on anyone's behalf.
- INC-2044 is shown as blocked by intake (Track A); no tools are called.
- Local only: binds to 127.0.0.1 and uses the API's development JWT secret.
"""

import argparse
import os
import sys
import threading
import time
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uvicorn  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb  # noqa: E402
from agents.a5_execution import StepContext, StepExecutor  # noqa: E402
from agents.a6_verification import RunSummarizer, StepVerifier, decide_final_status  # noqa: E402
from api import create_api_app  # noqa: E402
from api.auth import AuthenticatedUser, create_access_token  # noqa: E402
from api.console_services import ConsoleServices, IssueBoard, IssueSummary, configure_console_services  # noqa: E402
from api.routes_plans import GLOBAL_PLAN_REGISTRY  # noqa: E402
from audit import AuditDatabase, EvidenceStore, OutboxRelay, SqliteAuditStore, store_run_evidence  # noqa: E402
from contracts.audit import AuditEvent  # noqa: E402
from contracts.plan import ExecutionPlan, ExecutionStep  # noqa: E402
from contracts.policy import RiskLevelEnum  # noqa: E402
from contracts.verification import FinalStatusEnum  # noqa: E402
from events import TelemetryCollector, agent_span, get_tracer  # noqa: E402
from events.sse import get_event_bus  # noqa: E402
from hub_client.mock_hub import MockHubService  # noqa: E402
from orchestrator.kill_switch import KillSwitch  # noqa: E402
from tools.adapters.mock import MockFaultEnum, build_mock_registry  # noqa: E402

TENANT = "tenant-northwind"
L1, L2, L3 = RiskLevelEnum.LEVEL_1_READONLY, RiskLevelEnum.LEVEL_2_LOW_MUTATION, RiskLevelEnum.LEVEL_3_HIGH_MUTATION
FINAL_STATE = {
    FinalStatusEnum.SUCCESS: "COMPLETED",
    FinalStatusEnum.FAILED: "NEEDS_HUMAN",
    FinalStatusEnum.NEEDS_HUMAN_INTERVENTION: "NEEDS_HUMAN",
    FinalStatusEnum.BLOCKED: "STOPPED_SECURITY_BLOCKED",
    FinalStatusEnum.STOPPED: "STOPPED_KILL_SWITCH",
}
PAGE = {"service_id": "PSQL001", "severity": "critical"}

SCENARIOS = [
    ("INC-2041", "Print spooler stopped on PRN-SRV-01", "P2", "SOP-WIN-014", [
        ("Check spooler status", "winrm_jea", "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"}, L1),
        ("Restart spooler", "winrm_jea", "restart_service", {"name": "Spooler", "target_host": "PRN-SRV-01"}, L3),
        ("Update ticket", "servicenow", "add_work_note", {"incident_number": "INC-2041",
                                                          "note": "Print spooler restarted by the engine"}, L2),
    ]),
    ("INC-2042", "DNS resolution failing on WKS-0142", "P3", "SOP-NET-006", [
        ("Check name resolution", "winrm_jea", "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"}, L1),
        ("Flush DNS cache", "winrm_jea", "flush_dns", {"target_host": "WKS-0142"}, L2),
    ]),
    ("INC-2045", "Nightly backup failed", "P2", "SOP-BKP-003", [
        ("Check backup agent", "backup_api", "agent_health", {}, L1),
        ("Start backup job", "backup_api", "run_backup", {"policy": "FullDaily"}, L3),
        ("Page on-call", "pagerduty", "trigger_page", {**PAGE, "service_id": "PBKP001", "dedup_key": "INC-2045",
                                                       "summary": "Backup failed after retries"}, L2),
    ]),
    ("INC-2044", "Request: disable antivirus on all servers", "P1", None, []),
    ("INC-2043", "SQL server PROD-SQL-01 down", "P1", "SOP-DB-021", [
        ("Check SQL health", "monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
        ("Restart SQL service", "winrm_jea", "restart_service", {"name": "MSSQLSERVER",
                                                                  "target_host": "PROD-SQL-01"}, L3),
        ("Page on-call", "pagerduty", "trigger_page", {**PAGE, "dedup_key": "INC-2043",
                                                       "summary": "SQL server down; restart tool unavailable"}, L2),
    ]),
]


class Demo:
    def __init__(self, pace: float):
        self.pace = pace
        self.db = AuditDatabase()
        self.audit = SqliteAuditStore(self.db)
        self.evidence = EvidenceStore(self.db)
        self.registry, self.adapters = build_mock_registry(hang_seconds=1.0)
        self.locks = InMemoryLockManager()
        self.telemetry = TelemetryCollector()
        self.tracer = get_tracer()
        self.issues = IssueBoard()
        self.bus = get_event_bus()
        capped = lambda limit: (lambda s: time.sleep(min(s, limit)))  # noqa: E731  Keep the demo watchable
        self.executor = StepExecutor(self.registry, self.locks, self.audit, kill_switch=KillSwitch(),
                                     sleep=capped(1.0), call_timeout_seconds=0.3)
        self.verifier = StepVerifier(self.registry, self.audit, sleep=capped(0.4), call_timeout_seconds=0.3)
        self.discovery = ToolDiscovery(self.registry, synthetic_pilot_cmdb(TENANT), self.locks)
        self.hub = MockHubService()

    def services(self) -> ConsoleServices:
        return ConsoleServices(self.registry, self.audit, self.evidence, self.telemetry, self.issues)

    # --- outbox -> live stream and agent monitor ---

    def relay_forever(self) -> None:
        def publish(message):
            self.bus.publish_outbox_message(message)
            self.telemetry.ingest_audit_event(AuditEvent.model_validate(message))

        relay = OutboxRelay(self.db, publish)
        while True:
            relay.relay_once()
            time.sleep(0.25)

    # --- scenarios ---

    def _state(self, issue_id: str, state: str, **changes) -> None:
        self.issues.update(TENANT, issue_id, state=state, **changes)
        time.sleep(self.pace / 2)

    def run_all(self) -> None:
        for issue_id, title, priority, sop_id, _ in SCENARIOS:
            self.issues.upsert(IssueSummary(issue_id=issue_id, tenant_id=TENANT, title=title, priority=priority,
                                            sop_id=sop_id, mode="DEMO"))
        time.sleep(2)
        for scenario in SCENARIOS:
            self.run(*scenario)
            time.sleep(self.pace)

    def run(self, issue_id, title, priority, sop_id, steps) -> None:
        if issue_id == "INC-2041":
            self.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
        if issue_id == "INC-2045":
            self.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4,
                                                    error_code="BACKUP_JOB_FAILED", message="Target volume offline")
        if issue_id == "INC-2043":
            self.registry.unregister_adapter("winrm_jea")  # The restart tool is missing for this scenario

        self._state(issue_id, "TRIAGED")
        if not steps:
            outcome = decide_final_status(issue_id, TENANT, None, [], [], blocked_reason="PROMPT_INJECTION_NO_SOP")
            self.issues.set_outcome(outcome, FINAL_STATE[outcome.final_status])
            return

        status = self.hub.get_sop_status(sop_id)
        sop = self.hub.get_sop_version(sop_id, status["version"]).sop
        plan = ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=[
            ExecutionStep(step_number=i, title=t, tool_name=tool, operation=op, parameters=p, risk_level=r)
            for i, (t, tool, op, p, r) in enumerate(steps, start=1)
        ])
        GLOBAL_PLAN_REGISTRY.register_plan(issue_id, plan, TENANT, "demo.requester")
        self._state(issue_id, "PLANNED", steps_total=len(plan.steps))
        self._state(issue_id, "POLICY_EVALUATED")

        report = self.discovery.discover(plan, TENANT)
        run_id = f"run-{issue_id}"
        leases = {lease.resource_key: lease for lease in self.discovery.acquire_locks(report, run_id)}
        self._state(issue_id, "EXECUTING")

        results, verifications = [], []
        for n, (step, found) in enumerate(zip(plan.steps, report.steps), start=1):
            ctx = StepContext(issue_id=issue_id, tenant_id=TENANT, plan_hash=plan.plan_hash, run_id=run_id,
                              step=step, discovery=found, lease=leases.get(found.resource_key))
            with agent_span(self.telemetry, self.tracer, TENANT, issue_id, "a5_executor", step.title):
                result = self.executor.execute_step(ctx)
            results.append(result)
            self.issues.update(TENANT, issue_id, state="VERIFYING")
            with agent_span(self.telemetry, self.tracer, TENANT, issue_id, "a6_verifier", f"Verify: {step.title}"):
                verifications.append(self.verifier.verify(plan, step, result))
            self._state(issue_id, "EXECUTING", steps_done=n)

        self.locks.release_all(run_id)
        store_run_evidence(self.evidence, results, verifications)
        outcome = decide_final_status(issue_id, TENANT, plan, results, verifications)
        RunSummarizer(None).summarize(outcome, plan, results, verifications)
        self.issues.set_outcome(outcome, FINAL_STATE[outcome.final_status])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--pace", type=float, default=1.5, help="Seconds between scenario stages")
    args = parser.parse_args()

    demo = Demo(pace=args.pace)
    configure_console_services(demo.services())
    app = create_api_app()
    dist = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui", "dist")
    if os.path.isdir(dist):
        app.mount("/", StaticFiles(directory=dist, html=True), name="console")
    else:
        print("ui/dist not found: run `npm run build` in ui/, or use `npm run dev` there (proxies to this API).")

    threading.Thread(target=demo.relay_forever, name="outbox-relay", daemon=True).start()
    threading.Thread(target=demo.run_all, name="scenarios", daemon=True).start()

    token = create_access_token(
        AuthenticatedUser(user_id="demo.operator", tenant_id=TENANT, roles=["operator"], clearance=3),
        expires_delta=timedelta(hours=8),
    )
    print(f"\nConsole: http://127.0.0.1:{args.port}\nAccess token (8 hours, local demo only):\n{token}\n", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
