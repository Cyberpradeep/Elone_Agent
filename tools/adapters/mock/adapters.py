"""Mock Adapters for the Five Pilot Tools (B2).

Synthetic data only. Hosts, incidents and services below are invented for the
five demo scenarios (INC-2041 to INC-2045) and match the mock Hub SOPs.
"""

from datetime import datetime
import re
from typing import Any, Dict, List, Optional

from contracts.adapters import (
    AddWorkNoteInput,
    AgentHealthInput,
    CheckSqlInput,
    ExternalToolInput,
    FlushDnsInput,
    GetIncidentInput,
    GetJobStatusInput,
    GetServiceInput,
    NslookupInput,
    RestartServiceInput,
    RunBackupInput,
    SendEmailInput,
    ShellExecInput,
    SolandraResolveTicketInput,
    SolandraSearchUserInput,
    SolandraTempPasswordInput,
    SolandraVerifyIdentityInput,
    TriggerPageInput,
)
from execution_tools.ast_sandbox import scan_commands_for_ast_threats
from tools.adapters.base import AdapterError, RawReply
from tools.adapters.mock.base import MockAdapter
from tools.registry.specs import (
    BACKUP_API,
    EMAIL,
    EXTERNAL_TOOL,
    MONITORING,
    PAGERDUTY,
    SERVICENOW,
    SHELL_EXEC,
    SOLANDRA,
    WINRM_JEA,
)


class MockWinRMJEA(MockAdapter):
    """Windows services and DNS on synthetic test-lab hosts."""

    def __init__(self, **kwargs: Any):
        super().__init__(WINRM_JEA, **kwargs)
        self.hosts: Dict[str, Dict[str, Any]] = {
            "prn-srv-01": {  # INC-2041 print spooler
                "services": {"spooler": {"name": "Spooler", "status": "STOPPED", "start_type": "AUTOMATIC"}},
                "dns_records": {},
                "dns_cache_entries": 12,
            },
            "wks-0142": {  # INC-2042 DNS issue
                "services": {"dnscache": {"name": "Dnscache", "status": "RUNNING", "start_type": "AUTOMATIC"}},
                "dns_records": {"gateway.local": ["10.20.0.1"]},
                "dns_cache_entries": 0,  # Already flushed: lets the executor skip the step
            },
            "prod-sql-01": {  # INC-2043 SQL server down
                "services": {"mssqlserver": {"name": "MSSQLSERVER", "status": "STOPPED", "start_type": "AUTOMATIC"}},
                "dns_records": {},
                "dns_cache_entries": 4,
            },
        }

    def _host(self, target_host: str) -> Dict[str, Any]:
        host = self.hosts.get(target_host.lower())
        if host is None:
            raise AdapterError("HOST_UNREACHABLE", f"Host '{target_host}' did not respond on the JEA endpoint")
        return host

    def _service(self, target_host: str, name: str) -> Dict[str, Any]:
        service = self._host(target_host)["services"].get(name.lower())
        if service is None:
            raise AdapterError("SERVICE_NOT_FOUND", f"Service '{name}' does not exist on '{target_host}'")
        return service

    def set_service_status(self, target_host: str, name: str, status: str) -> None:
        with self._lock:
            self._service(target_host, name)["status"] = status

    def _op_get_service(self, req: GetServiceInput) -> RawReply:
        svc = self._service(req.target_host, req.name)
        return RawReply(output=dict(svc), raw={"cmdlet": "Get-Service", "result": dict(svc)})

    def _op_restart_service(self, req: RestartServiceInput) -> RawReply:
        svc = self._service(req.target_host, req.name)
        previous = svc["status"]
        svc["status"] = "RUNNING"
        return RawReply(
            output={"name": svc["name"], "previous_status": previous, "status": "RUNNING"},
            raw={"cmdlet": "Restart-Service", "service": svc["name"], "previous": previous},
        )

    def _op_nslookup(self, req: NslookupInput) -> RawReply:
        addresses = list(self._host(req.target_host)["dns_records"].get(req.target.lower(), []))
        return RawReply(
            output={"target": req.target, "resolved": bool(addresses), "addresses": addresses},
            raw={"cmdlet": "Resolve-DnsName", "answers": addresses},
        )

    def _op_flush_dns(self, req: FlushDnsInput) -> RawReply:
        host = self._host(req.target_host)
        cleared = host["dns_cache_entries"]
        host["dns_cache_entries"] = 0
        return RawReply(output={"flushed": True}, raw={"cmdlet": "Clear-DnsClientCache", "entries_cleared": cleared})


class MockMonitoring(MockAdapter):
    """Read-only monitoring API with synthetic SQL instance health."""

    def __init__(self, **kwargs: Any):
        super().__init__(MONITORING, **kwargs)
        self.sql_instances: Dict[str, Dict[str, Any]] = {
            "prod-sql-01": {
                "instance": "PROD-SQL-01",
                "reachable": False,
                "service_status": "STOPPED",
                "last_error": "Login timeout expired",
            },
        }

    def _op_check_sql(self, req: CheckSqlInput) -> RawReply:
        record = self.sql_instances.get(req.instance.lower())
        if record is None:
            raise AdapterError("INSTANCE_NOT_MONITORED", f"No monitor exists for '{req.instance}'")
        return RawReply(output=dict(record), raw={"monitor": "sql-health", "sample": dict(record)})


class MockBackupAPI(MockAdapter):
    """Backup platform with a healthy agent and an in-memory job list."""

    def __init__(self, **kwargs: Any):
        super().__init__(BACKUP_API, **kwargs)
        self.agent: Dict[str, Any] = {
            "healthy": True,
            "agent_version": "9.2.1",
            "last_success_at": datetime(2026, 11, 22, 2, 0, 0),
        }
        self.policies = {"fulldaily"}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.job_outcome = "SUCCEEDED"  # Status a new job ends in

    def _op_agent_health(self, req: AgentHealthInput) -> RawReply:
        return RawReply(output=dict(self.agent), raw={"endpoint": "/agent/health", "agent": dict(self.agent)})

    def _op_run_backup(self, req: RunBackupInput) -> RawReply:
        if req.policy.lower() not in self.policies:
            raise AdapterError("POLICY_NOT_FOUND", f"Backup policy '{req.policy}' does not exist")
        job_id = f"JOB-{len(self.jobs) + 1:04d}"
        self.jobs[job_id] = {"job_id": job_id, "status": self.job_outcome, "policy": req.policy}
        return RawReply(output={"job_id": job_id, "status": "QUEUED"}, raw={"endpoint": "/jobs", "job_id": job_id})

    def _op_get_job_status(self, req: GetJobStatusInput) -> RawReply:
        job = self.jobs.get(req.job_id)
        if job is None:
            raise AdapterError("JOB_NOT_FOUND", f"Backup job '{req.job_id}' does not exist")
        return RawReply(output={"job_id": job["job_id"], "status": job["status"]}, raw={"job": dict(job)})


class MockServiceNow(MockAdapter):
    """ServiceNow incidents for the five demo issues."""

    def __init__(self, **kwargs: Any):
        super().__init__(SERVICENOW, **kwargs)
        self.incidents: Dict[str, Dict[str, Any]] = {
            "INC-2041": {"state": "New", "short_description": "Print spooler stopped on PRN-SRV-01"},
            "INC-2042": {"state": "New", "short_description": "DNS resolution failing on WKS-0142"},
            "INC-2043": {"state": "New", "short_description": "SQL server PROD-SQL-01 down"},
            "INC-2044": {"state": "New", "short_description": "Request to disable antivirus"},
            "INC-2045": {"state": "New", "short_description": "Nightly backup failed"},
        }
        self.work_notes: Dict[str, List[Dict[str, str]]] = {}

    def _incident(self, number: str) -> Dict[str, Any]:
        incident = self.incidents.get(number)
        if incident is None:
            raise AdapterError("INCIDENT_NOT_FOUND", f"Incident '{number}' does not exist")
        return incident

    def _op_get_incident(self, req: GetIncidentInput) -> RawReply:
        incident = self._incident(req.incident_number)
        output = {"incident_number": req.incident_number, **incident}
        return RawReply(output=output, raw={"table": "incident", "record": output})

    def _op_add_work_note(self, req: AddWorkNoteInput) -> RawReply:
        self._incident(req.incident_number)
        notes = self.work_notes.setdefault(req.incident_number, [])
        note_id = f"NOTE-{sum(len(n) for n in self.work_notes.values()) + 1:04d}"
        notes.append({"note_id": note_id, "note": req.note})
        return RawReply(output={"incident_number": req.incident_number, "note_id": note_id}, raw={"note_id": note_id})


class MockPagerDuty(MockAdapter):
    """PagerDuty paging, deduplicated by dedup_key like the real Events API."""

    def __init__(self, **kwargs: Any):
        super().__init__(PAGERDUTY, **kwargs)
        self.services = {"PSQL001", "PBKP001", "PWIN001"}
        self.pages: Dict[str, Dict[str, Any]] = {}

    def _op_trigger_page(self, req: TriggerPageInput) -> RawReply:
        if req.service_id not in self.services:
            raise AdapterError("SERVICE_NOT_FOUND", f"PagerDuty service '{req.service_id}' does not exist")
        is_new = req.dedup_key not in self.pages
        if is_new:
            self.pages[req.dedup_key] = {"service_id": req.service_id, "summary": req.summary}
        return RawReply(
            output={"dedup_key": req.dedup_key, "accepted": True},
            raw={"status": "success", "deduplicated": not is_new},
        )


_SHELL_UNSAFE_RE = re.compile(r"[\r\n;&|`]|(?:\$\()")
_TPL_RE = re.compile(r"\{\{\s*(?:entities|variables)\.([A-Za-z0-9_.-]+)\s*\}\}")


class MockShellExec(MockAdapter):
    """Sandboxed mock adapter for AST-validated ingestion command steps."""

    def __init__(self, **kwargs: Any):
        super().__init__(SHELL_EXEC, **kwargs)
        self.executed_commands: List[Dict[str, Any]] = []
        self.scripted_outputs: Dict[str, Dict[str, Any]] = {}
        self.service_states: Dict[str, str] = {}

    def _render_command(self, req: ShellExecInput) -> str:
        params = dict(req.resolved_params)
        if req.target_host and "hostname" not in params:
            params["hostname"] = req.target_host

        def _subst(match: re.Match) -> str:
            key = match.group(1).strip()
            if key not in params or params[key] is None:
                return match.group(0)
            val = str(params[key])
            if _SHELL_UNSAFE_RE.search(val):
                raise AdapterError(
                    "UNSAFE_COMMAND_PARAMETER",
                    f"Parameter '{key}' contains forbidden shell metacharacters",
                )
            return val

        rendered = _TPL_RE.sub(_subst, req.command_template)
        threats = scan_commands_for_ast_threats([rendered])
        if threats:
            raise AdapterError("SECURITY_SANDBOX_BLOCKED", str(threats[0].get("description")))
        return rendered

    def _simulate(self, req: ShellExecInput, rendered: str) -> RawReply:
        for pattern, custom in self.scripted_outputs.items():
            if pattern.lower() in rendered.lower():
                return RawReply(
                    output={
                        "command": rendered,
                        "shell": req.shell,
                        "target_host": req.target_host,
                        "exit_code": int(custom.get("exit_code", 0)),
                        "stdout": str(custom.get("stdout", "")),
                        "stderr": str(custom.get("stderr", "")),
                        "mode": "mock",
                        "parsed_fields": dict(custom.get("parsed_fields", {})),
                    },
                    raw=custom,
                )

        low = rendered.lower()
        stdout = f"Simulated execution OK: {rendered}"
        parsed: Dict[str, Any] = {}
        svc_key = f"{req.target_host or 'localhost'}:{req.resolved_params.get('service_name', 'app')}"

        if "test-connection" in low or low.startswith("ping "):
            stdout = f"Reply from {req.target_host or 'target'}: bytes=32 time=2ms TTL=128"
            parsed["host_reachable"] = True
        elif "tracert" in low or "traceroute" in low:
            stdout = "Tracing route complete over 2 hops"
        elif "tasklist" in low:
            exe = req.resolved_params.get("executable", "Code.exe")
            stdout = f"Image Name                     PID Session Name\n{exe:<25} 4120 Console"
            parsed["process_running"] = True
        elif "reg query" in low:
            stdout = "ERROR: The system was unable to find the specified registry key or value."
            parsed["debugger_blocked"] = False
        elif "restart-service" in low or "start-service" in low:
            self.service_states[svc_key] = "Running"
            stdout = f"Service restarted and now Running on {req.target_host or 'localhost'}"
            parsed["service_restarted"] = True
        elif "get-service" in low:
            status = self.service_states.get(svc_key, "Stopped")
            stdout = f"Status: {status}\nName: {req.resolved_params.get('service_name', 'Spooler')}"
            parsed["status"] = status
        elif "get-eventlog" in low:
            stdout = "Index Time          EntryType   Source\n1042  Today         Error       Service Control Manager: unexpected termination"
        elif "curl" in low:
            stdout = "200"
            parsed["http_code"] = 200
        elif "gpupdate" in low:
            stdout = "Computer Policy update has completed successfully."

        return RawReply(
            output={
                "command": rendered,
                "shell": req.shell,
                "target_host": req.target_host,
                "exit_code": 0,
                "stdout": stdout,
                "stderr": "",
                "mode": "mock",
                "parsed_fields": parsed,
            },
            raw={"stdout": stdout, "exit_code": 0},
        )

    def _run_step(self, req: ShellExecInput) -> RawReply:
        rendered = self._render_command(req)
        self.executed_commands.append({"command": rendered, "target_host": req.target_host, "shell": req.shell})
        return self._simulate(req, rendered)

    def _op_run_readonly(self, req: ShellExecInput) -> RawReply:
        return self._run_step(req)

    def _op_run_mutating(self, req: ShellExecInput) -> RawReply:
        return self._run_step(req)


class MockSolandra(MockAdapter):
    """Mock adapter for CoreID / Solandra identity and ticketing workflows."""

    def __init__(self, **kwargs: Any):
        super().__init__(SOLANDRA, **kwargs)
        self.locked_users: Dict[str, str] = {}
        self.resolved_tickets: Dict[str, str] = {}

    def _op_search_user(self, req: SolandraSearchUserInput) -> RawReply:
        uid = f"USR-{req.employee_id}"
        status = self.locked_users.get(req.employee_id, "Locked")
        out = {"user_id": uid, "employee_id": req.employee_id, "status": status}
        return RawReply(output=out, raw=out)

    def _op_verify_caller_identity(self, req: SolandraVerifyIdentityInput) -> RawReply:
        verified = req.phone_last4 != "0000"
        out = {"verified": verified, "user_id": req.user_id}
        return RawReply(output=out, raw=out)

    def _op_generate_temporary_password(self, req: SolandraTempPasswordInput) -> RawReply:
        self.locked_users[req.user_id] = "Active"
        out = {"user_id": req.user_id, "reset_completed": True, "temporary_password": "Tmp!Reset9021"}
        return RawReply(output=out, raw=out)

    def _op_resolve_ticket(self, req: SolandraResolveTicketInput) -> RawReply:
        self.resolved_tickets[req.ticket_id] = req.resolution_note
        out = {"ticket_id": req.ticket_id, "status": "Resolved"}
        return RawReply(output=out, raw=out)


class MockEmail(MockAdapter):
    """Mock notification email adapter."""

    def __init__(self, **kwargs: Any):
        super().__init__(EMAIL, **kwargs)
        self.sent_emails: List[Dict[str, str]] = []

    def _op_send_email(self, req: SendEmailInput) -> RawReply:
        msg_id = f"MSG-{len(self.sent_emails) + 1:04d}"
        self.sent_emails.append({"message_id": msg_id, "to": req.to_email, "subject": req.subject, "body": req.body})
        out = {"to_email": req.to_email, "message_id": msg_id, "sent": True}
        return RawReply(output=out, raw=out)


class MockExternalTool(MockAdapter):
    """Extensible mock adapter for unseen platform/function tool_calls in future .md SOPs."""

    def __init__(self, **kwargs: Any):
        super().__init__(EXTERNAL_TOOL, **kwargs)
        self.invocations: List[Dict[str, Any]] = []
        self.custom_results: Dict[str, Dict[str, Any]] = {}

    def _invoke(self, req: ExternalToolInput) -> RawReply:
        key = f"{req.platform}.{req.function_name}"
        self.invocations.append({"platform": req.platform, "function_name": req.function_name, "inputs": dict(req.inputs)})
        result = self.custom_results.get(key, {"acknowledged": True, "inputs": dict(req.inputs)})
        out = {
            "platform": req.platform,
            "function_name": req.function_name,
            "status": "OK",
            "result": result,
        }
        return RawReply(output=out, raw=out)

    def _op_invoke_readonly(self, req: ExternalToolInput) -> RawReply:
        return self._invoke(req)

    def _op_invoke_mutating(self, req: ExternalToolInput) -> RawReply:
        return self._invoke(req)


def create_mock_adapters(hang_seconds: float = 0.5) -> Dict[str, MockAdapter]:
    """One fresh mock adapter per registered tool, keyed by tool name."""
    adapters: List[MockAdapter] = [
        MockWinRMJEA(hang_seconds=hang_seconds),
        MockMonitoring(hang_seconds=hang_seconds),
        MockBackupAPI(hang_seconds=hang_seconds),
        MockServiceNow(hang_seconds=hang_seconds),
        MockPagerDuty(hang_seconds=hang_seconds),
        MockShellExec(hang_seconds=hang_seconds),
        MockSolandra(hang_seconds=hang_seconds),
        MockEmail(hang_seconds=hang_seconds),
        MockExternalTool(hang_seconds=hang_seconds),
    ]
    return {adapter.tool_name: adapter for adapter in adapters}
