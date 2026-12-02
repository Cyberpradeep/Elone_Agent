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

  it("shows the result popup for a finished issue, once", async () => {
    render(<Console api={fakeApi()} onSignOut={() => undefined} />);
    fireEvent.click(await screen.findByText("Backup failed"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("INC-2045: Stopped: failed");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("marks Track A tabs as theirs", async () => {
    render(<Console api={fakeApi()} onSignOut={() => undefined} />);
    fireEvent.click(await screen.findByRole("tab", { name: "Execution plan" }));
    expect(screen.getByText(/built by Track A/)).toBeInTheDocument();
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
});
