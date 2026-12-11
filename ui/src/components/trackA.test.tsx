import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Api } from "../api/client";
import type { ExecutionPlan, PlanApprovalsData, RunReport, ScorecardsData } from "../api/types";
import { AutonomyTab } from "./AutonomyTab";
import { ExecutionPlanTab } from "./ExecutionPlanTab";
import { ReportTab } from "./ReportTab";
import { RunControls } from "./RunControls";

const SAMPLE_HASH = "a1b2c3d4e5f6".padEnd(64, "0");

const SAMPLE_PLAN: ExecutionPlan = {
  issue_id: "INC-2043",
  sop: { sop_id: "SOP-DB-021", version: "1.0.0", title: "SQL Recovery", classification: "RESTRICTED", canonical_hash: "c".repeat(64) },
  steps: [
    { step_number: 1, title: "Check SQL", tool_name: "monitoring", operation: "check_sql", parameters: { instance: "PROD-SQL-01" }, risk_level: 1, rollback_step: null, timeout_seconds: 30, requires_approval: false },
    { step_number: 2, title: "Restart SQL", tool_name: "winrm_jea", operation: "restart_service", parameters: { name: "MSSQLSERVER" }, risk_level: 4, rollback_step: { op: "stop_service" }, timeout_seconds: 60, requires_approval: true },
  ],
  plan_hash: SAMPLE_HASH,
  created_at: "2026-12-04T00:00:00",
};

const SAMPLE_APPROVALS: PlanApprovalsData = {
  issue_id: "INC-2043",
  plan_hash: SAMPLE_HASH,
  request: {
    request_id: "REQ-12345678",
    plan_hash: SAMPLE_HASH,
    step_numbers: [2],
    risk_level: 4,
    requester_id: "intake.bot",
    required_clearance: "RESTRICTED",
    created_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 3600_000).toISOString(),
  },
  record: { request_id: "REQ-12345678", status: "PENDING", approver_ids: ["lead.1"], rejection_reason: null, decided_at: null },
  is_authorized: false,
};

describe("Track A components", () => {
  it("renders ExecutionPlanTab steps, dual-approver count, and shows server 403 approval errors", async () => {
    const onApprove = vi.fn().mockRejectedValueOnce(new Error("SELF_APPROVAL_FORBIDDEN")).mockResolvedValueOnce(undefined);
    const onReject = vi.fn().mockResolvedValue(undefined);
    render(<ExecutionPlanTab plan={SAMPLE_PLAN} approvals={SAMPLE_APPROVALS} error={null} onApprove={onApprove} onReject={onReject} />);

    expect(screen.getByText("SOP-DB-021")).toBeInTheDocument();
    expect(screen.getByText("L4")).toBeInTheDocument();
    expect(screen.getByText("Approvers: 1/2 (lead.1)")).toBeInTheDocument();
    expect(screen.getByText(/Rollback defined/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("SELF_APPROVAL_FORBIDDEN");

    fireEvent.change(screen.getByLabelText("Approval or rejection reason"), { target: { value: "Maintenance window" } });
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(onReject).toHaveBeenCalledWith(SAMPLE_HASH, "Maintenance window"));
  });

  it("hides Approve/Reject for requester, L3 operator on L4 plan, and duplicate signer", async () => {
    const onApprove = vi.fn().mockResolvedValue(undefined);
    const onReject = vi.fn().mockResolvedValue(undefined);
    const l3PlanApprovals: PlanApprovalsData = {
      ...SAMPLE_APPROVALS,
      request: { ...SAMPLE_APPROVALS.request, risk_level: 3, requester_id: "op.1" },
      record: { request_id: "REQ-12345678", status: "PENDING", approver_ids: [], rejection_reason: null, decided_at: null },
    };

    const { rerender } = render(
      <ExecutionPlanTab
        plan={SAMPLE_PLAN}
        approvals={l3PlanApprovals}
        currentUser={{ user_id: "op.1", tenant_id: "tenant-northwind", roles: ["operator"], clearance: 3 }}
        error={null}
        onApprove={onApprove}
        onReject={onReject}
      />,
    );
    expect(screen.getByText(/Waiting for peer approval/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();

    rerender(
      <ExecutionPlanTab
        plan={SAMPLE_PLAN}
        approvals={SAMPLE_APPROVALS}
        currentUser={{ user_id: "op.2", tenant_id: "tenant-northwind", roles: ["operator"], clearance: 3 }}
        error={null}
        onApprove={onApprove}
        onReject={onReject}
      />,
    );
    expect(screen.getByText(/Requires lead_operator or security_reviewer \(L4\)/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();

    rerender(
      <ExecutionPlanTab
        plan={SAMPLE_PLAN}
        approvals={SAMPLE_APPROVALS}
        currentUser={{ user_id: "lead.1", tenant_id: "tenant-northwind", roles: ["lead_operator"], clearance: 4 }}
        error={null}
        onApprove={onApprove}
        onReject={onReject}
      />,
    );
    expect(screen.getByText(/You already signed \(1\/2\)/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();

    rerender(
      <ExecutionPlanTab
        plan={SAMPLE_PLAN}
        approvals={SAMPLE_APPROVALS}
        currentUser={{ user_id: "sec.1", tenant_id: "tenant-northwind", roles: ["security_reviewer"], clearance: 4 }}
        error={null}
        onApprove={onApprove}
        onReject={onReject}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(onApprove).toHaveBeenCalledWith(SAMPLE_HASH, undefined));
  });

  it("renders AutonomyTab scorecards and triggers two-step promotion", async () => {
    const data: ScorecardsData = {
      qualification_threshold: 10,
      scorecards: [{
        sop_id: "SOP-WIN-014", environment: "TEST", consecutive_successes: 10, total_runs: 10,
        successful_runs: 10, failed_runs: 0, is_qualified: true, is_promoted: false, promotion_approvers: [], active_mode: "SUPERVISED",
      }],
    };
    const onPromote = vi.fn(async () => ({ status: "PENDING_SECOND_APPROVER" }));
    render(<AutonomyTab data={data} error={null} onPromote={onPromote} />);

    expect(screen.getAllByText("10/10")).toHaveLength(2);
    expect(screen.getByText("ELIGIBLE")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Promote" }));
    expect(await screen.findByText(/PENDING_SECOND_APPROVER/)).toBeInTheDocument();
    expect(onPromote).toHaveBeenCalledWith("SOP-WIN-014", "TEST");
  });

  it("renders ReportTab integrity banners, steps, and approval audit entries", () => {
    const report: RunReport = {
      issue_id: "INC-2041", tenant_id: "tenant-northwind", sop_id: "SOP-WIN-014", sop_version: "1.0.0", plan_hash: SAMPLE_HASH,
      final_status: "SUCCESS", summary: "Spooler recovered.", summary_source: "template", next_action: "Close ticket.",
      escalate: false, reasons: [],
      steps: [{ step_number: 1, title: "Query Spooler", action: "winrm_jea.get_service", risk_level: 1, status: "SUCCEEDED", attempts: 1, verification: "NOT_REQUIRED", verification_summary: "Read-only", evidence: [{ evidence_id: "EVD-abc12345", kind: "OUTPUT" }] }],
      approvals: [{ event_type: "APPROVAL_GRANTED", actor: "op.1", at: "2026-12-04T09:00:00", details: {} }],
      audit_events: 8, audit_chain_valid: true, audit_chain_problem: null, evidence_complete: true,
    };
    render(<ReportTab report={report} error={null} />);
    expect(screen.getByText("Audit valid (8 events)")).toBeInTheDocument();
    expect(screen.getByText("Evidence complete")).toBeInTheDocument();
    expect(screen.getByText("EVD-abc12345")).toBeInTheDocument();
    expect(screen.getByText("APPROVAL_GRANTED")).toBeInTheDocument();
  });

  it("wires RunControls actions and kill-switch toggle", async () => {
    const onRefresh = vi.fn();
    const api = {
      startRun: vi.fn(async () => ({})),
      switchMode: vi.fn(async () => ({})),
      pauseRun: vi.fn(async () => ({})),
      resumeRun: vi.fn(async () => ({})),
      cancelRun: vi.fn(async () => ({})),
      requestHuman: vi.fn(async () => ({})),
      resetRun: vi.fn(async () => ({})),
      engageKillSwitch: vi.fn(async () => ({ engaged: true })),
      disengageKillSwitch: vi.fn(async () => ({ engaged: false })),
    } as unknown as Api;

    render(<RunControls api={api} issueId="INC-2041" currentMode="SUPERVISED" onRefresh={onRefresh} />);
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    fireEvent.change(screen.getByLabelText("Execution mode"), { target: { value: "SHADOW" } });
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Request Human" }));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    fireEvent.click(screen.getByRole("button", { name: "Kill Switch" }));
    fireEvent.change(screen.getByLabelText("New issue ID"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Custom ticket description"), { target: { value: "Spooler down on PRN-SRV-01" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit Ticket" }));

    await waitFor(() => expect(api.engageKillSwitch).toHaveBeenCalledTimes(1));
    expect(api.startRun).toHaveBeenCalledWith("INC-2041", "Remediate INC-2041", "SUPERVISED");
    expect(api.startRun).toHaveBeenCalledWith("INC-2060", "Spooler down on PRN-SRV-01", "SHADOW");
    expect(api.switchMode).toHaveBeenCalledWith("INC-2041", "SHADOW");
    expect(api.pauseRun).toHaveBeenCalledWith("INC-2041");
    expect(api.resumeRun).toHaveBeenCalledWith("INC-2041");
    expect(api.cancelRun).toHaveBeenCalledWith("INC-2041");
    expect(api.requestHuman).toHaveBeenCalledWith("INC-2041");
    expect(api.resetRun).toHaveBeenCalledWith("INC-2041");
    expect(screen.getByRole("button", { name: "Disengage Kill Switch" })).toBeInTheDocument();
  });

  it("preserves a newly typed issue id and description when the previous submit resolves", async () => {
    const onRefresh = vi.fn();
    let resolveStart: ((value: unknown) => void) | undefined;
    const api = {
      startRun: vi.fn(() => new Promise<unknown>((resolve) => { resolveStart = resolve; })),
    } as unknown as Api;

    render(<RunControls api={api} issueId="INC-2041" currentMode="SUPERVISED" onRefresh={onRefresh} />);

    fireEvent.change(screen.getByLabelText("New issue ID"), { target: { value: "INC-2042" } });
    fireEvent.change(screen.getByLabelText("Custom ticket description"), { target: { value: "First ticket" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit Ticket" }));
    await waitFor(() => expect(api.startRun).toHaveBeenCalledWith("INC-2042", "First ticket", "SUPERVISED"));

    // The user starts the next ticket while the first submit is still in flight.
    fireEvent.change(screen.getByLabelText("New issue ID"), { target: { value: "INC-2099" } });
    fireEvent.change(screen.getByLabelText("Custom ticket description"), { target: { value: "Second ticket" } });

    await act(async () => { resolveStart?.({}); });

    expect(screen.getByLabelText("New issue ID")).toHaveValue("INC-2099");
    expect(screen.getByLabelText("Custom ticket description")).toHaveValue("Second ticket");
  });

  it("disables invalid RunControls dock buttons based on issue state", () => {
    const noop = vi.fn(async () => ({}));
    const api = {
      startRun: noop,
      switchMode: noop,
      pauseRun: noop,
      resumeRun: noop,
      cancelRun: noop,
      requestHuman: noop,
      resetRun: noop,
      engageKillSwitch: vi.fn(async () => ({ engaged: true })),
      disengageKillSwitch: vi.fn(async () => ({ engaged: false })),
    } as unknown as Api;

    const { rerender } = render(
      <RunControls api={api} issueId="INC-2041" issueState="RECEIVED" currentMode="SUPERVISED" onRefresh={vi.fn()} />,
    );
    expect(screen.getByRole("button", { name: "Start" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Resume" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reset" })).toBeDisabled();

    rerender(<RunControls api={api} issueId="INC-2041" issueState="PAUSED" currentMode="SUPERVISED" onRefresh={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Resume" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reset" })).toBeEnabled();

    rerender(
      <RunControls api={api} issueId="INC-2041" issueState="COMPLETED" currentMode="SUPERVISED" onRefresh={vi.fn()} />,
    );
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Resume" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Request Human" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reset" })).toBeEnabled();
  });

  it("shows live attempt and retry progress in ExecutionPlanTab from stream events", () => {
    const streamItems = [
      {
        seq: 1,
        event: {
          event_id: "EVT-1",
          tenant_id: "tenant-northwind",
          issue_id: "INC-2043",
          agent: "a5_executor",
          event_type: "TOOL_INVOKED",
          status: "WARNING" as const,
          message: "Calling winrm_jea.restart_service (attempt 2, prev=COMMAND_EXECUTION_FAILED, backoff=1050 ms)",
          step_number: 2,
          duration_ms: null,
          retry: 1,
          evidence_id: null,
          timestamp: "2026-12-09T09:00:00Z",
        },
      },
    ];
    render(
      <ExecutionPlanTab
        plan={SAMPLE_PLAN}
        approvals={null}
        events={streamItems}
        error={null}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );
    expect(screen.getByText(/2 att · 1 retry/i)).toBeInTheDocument();
    expect(screen.getByText(/Calling winrm_jea\.restart_service \(attempt 2/i)).toBeInTheDocument();
  });
});
