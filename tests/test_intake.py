from agents.intake.node import intake_agent
from shared.asset_lookup import extract_and_lookup_asset
from okf_engine import parse_sops_catalog_index


def test_asset_lookup_enrichment():
    ticket_raw = "Hi, my email is jordan.lee@northwind.internal. Internet issue on laptop."
    entities = extract_and_lookup_asset(ticket_raw, {"email": "jordan.lee@northwind.internal"})
    assert entities.get("hostname") == "WKS-103"
    assert entities.get("emp_id") == "EL-003"
    assert entities.get("username") == "svc_ops3"


def test_sops_catalog_scanner():
    catalog = parse_sops_catalog_index()
    assert isinstance(catalog, dict)
    assert len(catalog) >= 0


def test_intake_agent_node_routing():
    initial_state = {
        "ticket_id": 999,
        "customer_email": "jordan.lee@northwind.internal",
        "category": "network",
        "ticket_raw": "Network connection drops on laptop. Email jordan.lee@northwind.internal",
        "entities": {"email": "jordan.lee@northwind.internal"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.goto in ["planner_agent", "orchestration_agent"]
    assert "intent" in cmd.update
    assert "category" in cmd.update


def test_unauthorized_application_escalation():
    initial_state = {
        "ticket_id": 1002,
        "customer_email": "priya.nair@northwind.internal",
        "category": "software",
        "ticket_raw": "Please unblock Torrent application (torrent.exe) for email priya.nair@northwind.internal",
        "entities": {"email": "priya.nair@northwind.internal", "executable": "torrent.exe", "emp_id": "EL-002"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.goto == "orchestration_agent"
    assert cmd.update.get("workflow_status") == "escalated"
    assert cmd.update.get("entities", {}).get("catalog_permission_approved") == "false"


def test_authorized_application_pass():
    initial_state = {
        "ticket_id": 1003,
        "customer_email": "priya.nair@northwind.internal",
        "category": "software",
        "ticket_raw": "Please unblock VS Code application (Code.exe) for email priya.nair@northwind.internal",
        "entities": {"email": "priya.nair@northwind.internal", "executable": "Code.exe", "emp_id": "EL-002"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.update.get("entities", {}).get("catalog_permission_approved") == "true"


def test_tool_sop_account_unlock_triage():
    initial_state = {
        "ticket_id": 1004,
        "customer_email": "priya.nair@northwind.internal",
        "category": "logins",
        "ticket_raw": "My user account is locked. Please unlock my account for email priya.nair@northwind.internal",
        "entities": {"email": "priya.nair@northwind.internal"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.goto in ["planner_agent", "orchestration_agent"]
    assert "email" in cmd.update.get("entities", {})


def test_unknown_employee_email_escalation():
    initial_state = {
        "ticket_id": 1005,
        "customer_email": "unknown_employee999@external.com",
        "category": "logins",
        "ticket_raw": "Please unlock my account for email unknown_employee999@external.com",
        "entities": {"email": "unknown_employee999@external.com"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.goto == "orchestration_agent"
    assert cmd.update.get("workflow_status") == "escalated"
    assert "Asset Management" in cmd.update.get("orchestrator_reasoning", "")


def test_john_doe_denied_application_policy():
    initial_state = {
        "ticket_id": 1006,
        "customer_email": "john.doe@testcorp.com",
        "category": "software",
        "ticket_raw": "Please unblock VS Code application (Code.exe) for email john.doe@testcorp.com",
        "entities": {"email": "john.doe@testcorp.com", "executable": "Code.exe", "emp_id": "EL-005"},
        "workflow_status": "pending",
        "audit_log": []
    }
    cmd = intake_agent(initial_state)
    assert cmd.goto == "orchestration_agent"
    assert cmd.update.get("workflow_status") == "escalated"
    assert cmd.update.get("entities", {}).get("catalog_permission_approved") == "false"




