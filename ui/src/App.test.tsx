import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Api } from "./api/client";
import { App, Console } from "./App";
import { issue } from "./test/fixtures";

function fakeApi(issues = [issue(), issue({ issue_id: "INC-2045", title: "Backup failed", final_status: "FAILED",
  reasons: ["STEP_2_FAILED:RETRIES_EXHAUSTED"], next_action: "Escalate." })]): Api {
  return {
    listIssues: vi.fn(async () => issues),
    tools: vi.fn(async () => []),
    requiredTools: vi.fn(async () => []),
    auditEvents: vi.fn(async () => []),
    verifyChain: vi.fn(),
    monitor: vi.fn(async () => ({ agents: [], totals: { tokens_in: 0, tokens_out: 0, cost_usd: 0, cost_complete: true, tool_calls: 0, retries: 0 } })),
    getPlan: vi.fn(async () => ({
      issue_id: "INC-2041",
      sop: { sop_id: "SOP-WIN-014", version: "1.0.0", title: "Spooler", classification: "INTERNAL", canonical_hash: "a".repeat(64) },
      steps: [{ step_number: 1, title: "Query Spooler", tool_name: "winrm_jea", operation: "get_service", parameters: { name: "Spooler" }, risk_level: 1, rollback_step: null, timeout_seconds: 30, requires_approval: false }],
      plan_hash: "b".repeat(64),
      created_at: "2026-12-04T00:00:00",
    })),
    getApprovals: vi.fn(async () => null),
    approvePlan: vi.fn(async () => ({ is_authorized: true })),
    rejectPlan: vi.fn(async () => ({ is_authorized: false })),
    getReport: vi.fn(async () => null),
    scorecards: vi.fn(async () => ({ qualification_threshold: 10, scorecards: [] })),
    promoteAutonomy: vi.fn(async () => ({ status: "PROMOTED" })),
    startRun: vi.fn(async () => ({})),
    switchMode: vi.fn(async () => ({})),
    pauseRun: vi.fn(async () => ({})),
    resumeRun: vi.fn(async () => ({})),
    cancelRun: vi.fn(async () => ({})),
    requestHuman: vi.fn(async () => ({})),
    resetRun: vi.fn(async () => ({})),
    killSwitchStatus: vi.fn(async () => ({ engaged: false, global_engaged: false, thread_engaged: false })),
    engageKillSwitch: vi.fn(async () => ({ engaged: true })),
    disengageKillSwitch: vi.fn(async () => ({ engaged: false })),
    streamUrl: (id: string) => `/api/v1/events/stream?issue_id=${id}`,
    token: "aaa.bbb.ccc",
  } as unknown as Api;
}

// The live terminal opens a stream; give it a fetch that never answers.
globalThis.fetch = vi.fn(() => new Promise<Response>(() => undefined)) as unknown as typeof fetch;

describe("Console", () => {
  it("lists issues, selects the first, and shows the state strip and tabs", async () => {
    render(<Console api={fakeApi()} onSignOut={() => undefined} />);
    expect(await screen.findByText("Print spooler stopped")).toBeInTheDocument();
    expect(screen.getByText("executing")).toHaveAttribute("aria-current", "step");
    expect(screen.getByRole("tab", { name: "Live terminal" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("log")).toBeInTheDocument();
  });

  it("does not pop ResultPopup for pre-existing finished issues, but opens once on live completion", async () => {
    const liveIssues = [
      issue({ issue_id: "INC-2041", state: "EXECUTING", final_status: null }),
      issue({
        issue_id: "INC-2045",
        title: "Backup failed",
        state: "COMPLETED",
        final_status: "FAILED",
        reasons: ["STEP_2_FAILED:RETRIES_EXHAUSTED"],
        next_action: "Escalate.",
      }),
    ];
    let currentList = liveIssues;
    const api = {
      ...fakeApi(liveIssues),
      listIssues: vi.fn(async () => currentList),
    } as unknown as Api;

    render(<Console api={api} onSignOut={() => undefined} />);
    fireEvent.click(await screen.findByText("Backup failed"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    currentList = [
      issue({ issue_id: "INC-2041", state: "COMPLETED", final_status: "SUCCESS", next_action: "Verify logs." }),
      liveIssues[1],
    ];
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("INC-2041: Resolved");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("syncs global Kill Switch state from the backend on load", async () => {
    const api = {
      ...fakeApi(),
      killSwitchStatus: vi.fn(async () => ({ engaged: true, global_engaged: true, thread_engaged: false })),
    } as unknown as Api;
    render(<Console api={api} onSignOut={() => undefined} />);
    expect(await screen.findByRole("button", { name: "Disengage Kill Switch" })).toBeInTheDocument();
  });

  it("renders Track A tabs dynamically in place of placeholder", async () => {
    render(<Console api={fakeApi()} onSignOut={() => undefined} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Execution plan" }));
    expect(await screen.findByText(/winrm_jea\.get_service/)).toBeInTheDocument();
  });

  it("loads the Tools and Audit tabs on demand", async () => {
    const api = fakeApi();
    render(<Console api={api} onSignOut={() => undefined} />);
    await screen.findByText("Print spooler stopped");
    expect(api.tools).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Tools" }));
    expect(await screen.findByText("Tool registry")).toBeInTheDocument();
    expect(api.tools).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Audit trail" }));
    expect(await screen.findByRole("button", { name: "Verify chain" })).toBeInTheDocument();
    expect(api.auditEvents).toHaveBeenCalledWith("INC-2041");
  });
});

function makeJwt(payload: Record<string, unknown>): string {
  const b64url = (obj: unknown) =>
    btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64url({ alg: "HS256", typ: "JWT" })}.${b64url(payload)}.sig`;
}

describe("App", () => {
  it("asks for sign-in when there is no token, and signs out", async () => {
    sessionStorage.clear();
    render(<App apiFactory={() => fakeApi()} />);
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "aaa.bbb.ccc" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("SOP Execution Console", { selector: "h1" })).toBeInTheDocument();
    expect(sessionStorage.getItem("elone.console.token")).toBe("aaa.bbb.ccc");
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(screen.getByLabelText("Access token")).toBeInTheDocument();
    expect(sessionStorage.getItem("elone.console.token")).toBeNull();
  });

  it("shows signed-in user identity pill and requester vs approver gate banners", async () => {
    const op1Token = makeJwt({ sub: "op.1", tenant_id: "tenant-northwind", roles: ["operator"], clearance: 3 });
    const op2Token = makeJwt({ sub: "op.2", tenant_id: "tenant-northwind", roles: ["operator"], clearance: 3 });
    const awaitingIssue = issue({ issue_id: "INC-2060", state: "AWAITING_APPROVAL" });
    const pendingApprovals = {
      issue_id: "INC-2060",
      plan_hash: "b".repeat(64),
      request: {
        request_id: "REQ-12345678",
        plan_hash: "b".repeat(64),
        step_numbers: [1],
        risk_level: 3,
        requester_id: "op.1",
        required_clearance: "INTERNAL",
        created_at: new Date().toISOString(),
        expires_at: new Date(Date.now() + 3600_000).toISOString(),
      },
      record: { request_id: "REQ-12345678", status: "PENDING", approver_ids: [], rejection_reason: null, decided_at: null },
      is_authorized: false,
    };

    const op1Api = {
      ...fakeApi([awaitingIssue]),
      getApprovals: vi.fn(async () => pendingApprovals),
      token: op1Token,
    } as unknown as Api;

    sessionStorage.clear();
    const { unmount } = render(<App apiFactory={(t) => (t === op1Token ? op1Api : { ...op1Api, token: t })} />);
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: op1Token } });
    expect(screen.getByRole("status")).toHaveTextContent(/Detected account:\s*op\.1/i);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const pill = await screen.findByLabelText("Signed in user");
    expect(pill).toHaveTextContent("op.1");
    expect(pill).toHaveTextContent("operator");
    expect(pill).toHaveTextContent("L3");
    expect(await screen.findByText(/Waiting for Approval/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "View Execution Plan" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Review & Approve Plan" })).not.toBeInTheDocument();

    unmount();
    sessionStorage.clear();
    render(<App apiFactory={() => ({ ...op1Api, token: op2Token })} />);
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: op2Token } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByLabelText("Signed in user")).toHaveTextContent("op.2");
    expect(await screen.findByRole("button", { name: "Review & Approve Plan" })).toBeInTheDocument();
  });

  it("switches to Live terminal and starts background resume on approval, showing live banner when running", async () => {
    const op2Token = makeJwt({ sub: "op.2", tenant_id: "tenant-northwind", roles: ["operator"], clearance: 3 });
    const awaitingIssue = issue({ issue_id: "INC-2060", state: "AWAITING_APPROVAL" });
    const pendingApprovals = {
      issue_id: "INC-2060",
      plan_hash: "b".repeat(64),
      request: {
        request_id: "REQ-12345678",
        plan_hash: "b".repeat(64),
        step_numbers: [1],
        risk_level: 3,
        requester_id: "op.1",
        required_clearance: "INTERNAL",
        created_at: new Date().toISOString(),
        expires_at: new Date(Date.now() + 3600_000).toISOString(),
      },
      record: { request_id: "REQ-12345678", status: "PENDING", approver_ids: [], rejection_reason: null, decided_at: null },
      is_authorized: false,
    };
    const api = {
      ...fakeApi([awaitingIssue]),
      getApprovals: vi.fn(async () => pendingApprovals),
      token: op2Token,
    } as unknown as Api;

    render(<Console api={api} onSignOut={() => undefined} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review & Approve Plan" }));
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));

    expect(await screen.findByRole("tab", { name: "Live terminal" })).toHaveAttribute("aria-selected", "true");
    expect(api.resumeRun).toHaveBeenCalledWith("INC-2060", true);

    render(<Console api={fakeApi([issue({ issue_id: "INC-2061", state: "EXECUTING" })])} onSignOut={() => undefined} />);
    expect(await screen.findByRole("status", { name: "Live execution status" })).toHaveTextContent("Execution Running");
  });
});
