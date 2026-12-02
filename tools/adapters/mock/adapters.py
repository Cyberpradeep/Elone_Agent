"""Mock Adapters for the Five Pilot Tools (B2).

Synthetic data only. Hosts, incidents and services below are invented for the
five demo scenarios (INC-2041 to INC-2045) and match the mock Hub SOPs.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from contracts.adapters import (
    AddWorkNoteInput,
    AgentHealthInput,
    CheckSqlInput,
    FlushDnsInput,
    GetIncidentInput,
    GetJobStatusInput,
    GetServiceInput,
    NslookupInput,
    RestartServiceInput,
    RunBackupInput,
    TriggerPageInput,
)
from tools.adapters.base import AdapterError, RawReply
from tools.adapters.mock.base import MockAdapter
from tools.registry.specs import BACKUP_API, MONITORING, PAGERDUTY, SERVICENOW, WINRM_JEA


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


def create_mock_adapters(hang_seconds: float = 0.5) -> Dict[str, MockAdapter]:
    """One fresh mock adapter per pilot tool, keyed by tool name."""
    adapters: List[MockAdapter] = [
        MockWinRMJEA(hang_seconds=hang_seconds),
        MockMonitoring(hang_seconds=hang_seconds),
        MockBackupAPI(hang_seconds=hang_seconds),
        MockServiceNow(hang_seconds=hang_seconds),
        MockPagerDuty(hang_seconds=hang_seconds),
    ]
    return {adapter.tool_name: adapter for adapter in adapters}
