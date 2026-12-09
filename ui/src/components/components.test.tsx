import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { AuditEventRow, StreamItem } from "../api/types";
import { AuditTab } from "./AuditTab";
import { EvidenceModal } from "./EvidenceModal";
import { IssueList } from "./IssueList";
import { LiveTerminal } from "./LiveTerminal";
import { LoginGate } from "./LoginGate";
import { ResultPopup } from "./ResultPopup";
import { StateStrip } from "./StateStrip";
import { ToolsTab } from "./ToolsTab";
import { AgentMonitor } from "./AgentMonitor";
import { issue } from "../test/fixtures";

const item = (seq: number, agent: string, status: StreamItem["event"]["status"], message: string): StreamItem => ({
  seq,
  event: {
    event_id: `EVT-${seq}`,
    tenant_id: "tenant-northwind",
    issue_id: "INC-2041",
    agent,
    event_type: "TOOL_INVOKED",
    status,
    message,
    step_number: 1,
    duration_ms: seq === 2 ? 1500 : null,
    retry: seq === 2 ? 1 : null,
    evidence_id: seq === 2 ? "EVD-0123456789ab" : null,
    timestamp: "2026-11-24T09:00:00",
  },
});

describe("IssueList", () => {
  it("shows priority, SOP, status and step counts, and selects", () => {
    const onSelect = vi.fn();
    render(
      <IssueList
        issues={[issue(), issue({ issue_id: "INC-2044", sop_id: null, priority: "P1", final_status: "BLOCKED",
                                  steps_total: 0, steps_done: 0 })]}
        error={null}
        selected="INC-2041"
        onSelect={onSelect}
      />,
    );
    expect(screen.getByText("SOP-WIN-014")).toBeInTheDocument();
    expect(screen.getByText("1/3 steps")).toBeInTheDocument();
    expect(screen.getByText("no SOP")).toBeInTheDocument();
    expect(screen.getByText("BLOCKED")).toHaveClass("badge-bad");
    fireEvent.click(screen.getByText("INC-2044"));
    expect(onSelect).toHaveBeenCalledWith("INC-2044");
    expect(screen.getByText("INC-2041").closest("button")).toHaveAttribute("aria-current", "true");
  });

  it("shows load errors", () => {
    render(<IssueList issues={null} error="HTTP 503" selected={null} onSelect={() => undefined} />);
    expect(screen.getByRole("alert")).toHaveTextContent("HTTP 503");
  });

  it("filters issues by search query and separates Resolved vs Attention KPIs", () => {
    render(
      <IssueList
        issues={[
          issue({ issue_id: "INC-2041", title: "Spooler stopped", state: "RECEIVED" }),
          issue({ issue_id: "INC-2042", title: "DNS flush", final_status: "SUCCESS", state: "COMPLETED" }),
          issue({ issue_id: "INC-2045", title: "Backup failed", final_status: "FAILED", state: "NEEDS_HUMAN" }),
        ]}
        error={null}
        selected="INC-2041"
        onSelect={() => undefined}
      />,
    );
    expect(screen.getByText("3 open · 1 attn")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Filter issues"), { target: { value: "DNS" } });
    expect(screen.getByText("DNS flush")).toBeInTheDocument();
    expect(screen.queryByText("Spooler stopped")).not.toBeInTheDocument();
  });
});

describe("StateStrip", () => {
  it("marks earlier states done and the current state", () => {
    render(<StateStrip state="EXECUTING" />);
    expect(screen.getByText("executing")).toHaveAttribute("aria-current", "step");
    expect(screen.getByText("planned")).toHaveClass("state-done");
    expect(screen.getByText("verifying")).toHaveClass("state-todo");
  });

  it("highlights a stop state", () => {
    render(<StateStrip state="NEEDS_HUMAN" />);
    expect(screen.getByText("needs human")).toHaveClass("state-current");
  });
});

describe("LiveTerminal", () => {
  const items = [
    item(1, "a5_executor", "STARTED", "Calling backup_api.run_backup (attempt 1)"),
    item(2, "a5_executor", "FAILED", "backup_api.run_backup -> FAILED BACKUP_JOB_FAILED"),
    item(3, "a6_verifier", "SUCCEEDED", "Step 1 verification: PASSED"),
  ];

  it("shows status, duration, retry and evidence id per event", () => {
    render(<LiveTerminal items={items} status="open" missedEvents={false} />);
    const row = screen.getByText(/FAILED BACKUP_JOB_FAILED/).closest("tr") as HTMLElement;
    expect(within(row).getByText("1500 ms")).toBeInTheDocument();
    expect(within(row).getByText("retry 1")).toBeInTheDocument();
    expect(within(row).getByText("EVD-0123456789ab")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Live");
  });

  it("filters by agent and status", () => {
    render(<LiveTerminal items={items} status="open" missedEvents={false} />);
    fireEvent.change(screen.getByLabelText(/Agent/), { target: { value: "a6_verifier" } });
    expect(screen.queryByText(/run_backup/)).not.toBeInTheDocument();
    expect(screen.getByText(/verification: PASSED/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Agent/), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText(/Status/), { target: { value: "FAILED" } });
    expect(screen.getAllByRole("row")).toHaveLength(1);
  });

  it("tells the operator about missed events and reconnecting", () => {
    render(<LiveTerminal items={[]} status="reconnecting" missedEvents />);
    expect(screen.getByRole("alert")).toHaveTextContent("Audit trail tab has the complete history");
    expect(screen.getByRole("status")).toHaveTextContent("Reconnecting");
  });

  it("renders event text as text, never as HTML", () => {
    render(<LiveTerminal items={[item(9, "a5_executor", "INFO", "<img src=x onerror=alert(1)>")]} status="open" missedEvents={false} />);
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("opens evidence inspector when clicking an evidence id", () => {
    const onInspect = vi.fn();
    render(<LiveTerminal items={items} status="open" missedEvents={false} onInspectEvidence={onInspect} />);
    fireEvent.click(screen.getByRole("button", { name: "EVD-0123456789ab" }));
    expect(onInspect).toHaveBeenCalledWith("EVD-0123456789ab");
  });
});

describe("AuditTab", () => {
  const events: AuditEventRow[] = [1, 2].map((n) => ({
    sequence_number: n,
    event_id: `EVT-${n}`,
    event_type: "STEP_STARTED",
    issue_id: "INC-2041",
    tenant_id: "tenant-northwind",
    timestamp: "2026-11-24T09:00:00",
    actor: "a5_executor",
    payload: { step_number: n, password: "[REDACTED]" },
    previous_event_hash: "0".repeat(64),
    event_hash: `${n}`.repeat(64),
  }));

  it("verifies a valid chain", async () => {
    const onVerify = vi.fn(async () => ({
      tenant_id: "t", issue_id: "INC-2041", valid: true, events_checked: 2, head_hash: "2".repeat(64),
      first_bad_sequence: null, reason: null,
    }));
    render(<AuditTab events={events} error={null} onVerify={onVerify} />);
    fireEvent.click(screen.getByRole("button", { name: "Verify chain" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Chain valid: 2 events checked");
  });

  it("shows a broken chain and highlights the bad event", async () => {
    const onVerify = vi.fn(async () => ({
      tenant_id: "t", issue_id: "INC-2041", valid: false, events_checked: 2, head_hash: null,
      first_bad_sequence: 2, reason: "Event content does not match its hash",
    }));
    render(<AuditTab events={events} error={null} onVerify={onVerify} />);
    fireEvent.click(screen.getByRole("button", { name: "Verify chain" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Chain BROKEN at event 2");
    expect(screen.getByRole("button", { name: "2" }).closest("tr")).toHaveClass("bad-row");
  });

  it("expands an event's payload", () => {
    render(<AuditTab events={events} error={null} onVerify={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "1" }));
    expect(screen.getByText(/"password": "\[REDACTED\]"/)).toBeInTheDocument();
  });

  it("reports when verification itself fails", async () => {
    render(<AuditTab events={events} error={null} onVerify={vi.fn(async () => Promise.reject(new Error("HTTP 503")))} />);
    fireEvent.click(screen.getByRole("button", { name: "Verify chain" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 503");
  });

  it("expands an agent execution dropdown showing detailed logs and evidence triggers", () => {
    const onInspect = vi.fn();
    const richEvents: AuditEventRow[] = [
      {
        sequence_number: 1, event_id: "EVT-1", event_type: "ISSUE_RECEIVED", issue_id: "INC-2041", tenant_id: "t",
        timestamp: "2026-11-24T09:00:00", actor: "a1_intake",
        payload: { match_source: "llm", matched_sop: "SOP-WIN-014", confidence: 0.92, duration_ms: 140 },
        previous_event_hash: "0".repeat(64), event_hash: "1".repeat(64),
      },
      {
        sequence_number: 2, event_id: "EVT-2", event_type: "STEP_FINISHED", issue_id: "INC-2041", tenant_id: "t",
        timestamp: "2026-11-24T09:00:01", actor: "a5_executor",
        payload: { step_number: 1, status: "SUCCEEDED", attempts: 2, retries: 1, duration_ms: 820, evidence_ids: ["EVD-deadbeef12"] },
        previous_event_hash: "1".repeat(64), event_hash: "2".repeat(64),
      },
    ];
    render(<AuditTab events={richEvents} error={null} onVerify={vi.fn()} onInspectEvidence={onInspect} />);
    const toggle = screen.getByRole("button", { name: /A5 · Step Executor/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const agentPanel = screen.getByLabelText("Agent executions");
    expect(within(agentPanel).getByText(/2 attempts, 1 retry/)).toBeInTheDocument();
    fireEvent.click(within(agentPanel).getByRole("button", { name: "EVD-deadbeef12" }));
    expect(onInspect).toHaveBeenCalledWith("EVD-deadbeef12");
  });
});

describe("EvidenceModal", () => {
  it("renders command, stdout, stderr, and parsed fields", () => {
    render(
      <EvidenceModal
        evidenceId="EVD-12345678"
        loading={false}
        error={null}
        onClose={() => undefined}
        record={{
          evidence_id: "EVD-12345678", tenant_id: "t", issue_id: "INC-2041", step_number: 2,
          invocation_id: "INV-1", kind: "TOOL_OUTPUT", content_sha256: "a".repeat(64),
          truncated: false, captured_at: "2026-11-24T09:00:00",
          content: { output: { mode: "real", command: "Get-Service Spooler", exit_code: 0, stdout: "Running", stderr: "", parsed_fields: { status: "Running" } } },
        }}
      />,
    );
    expect(screen.getByText("Get-Service Spooler")).toBeInTheDocument();
    expect(screen.getByText("exit=0")).toBeInTheDocument();
    expect(screen.getAllByText("Running").length).toBeGreaterThanOrEqual(2);
  });
});

describe("AgentMonitor pipeline roster and pre-run terminal prompt", () => {
  it("renders full A1-A6 pipeline roster even before any agent activity", () => {
    render(<AgentMonitor error={null} data={{ agents: [], totals: { tokens_in: 0, tokens_out: 0, cost_usd: 0, cost_complete: true, tool_calls: 0, retries: 0 } }} />);
    expect(screen.getByRole("article", { name: "a1_intake" })).toBeInTheDocument();
    expect(screen.getByRole("article", { name: "output_validator" })).toBeInTheDocument();
    expect(screen.getByRole("article", { name: "a6_verifier" })).toBeInTheDocument();
  });

  it("shows informative pre-run state when an issue has not executed yet", () => {
    render(
      <LiveTerminal
        items={[]}
        status="open"
        missedEvents={false}
        issue={issue({ issue_id: "INC-2041", title: "Spooler stuck", state: "RECEIVED", mode: "SUPERVISED" })}
      />,
    );
    expect(screen.getByText(/INC-2041 has not run yet/i)).toBeInTheDocument();
    expect(screen.getByText(/Mode is SUPERVISED/i)).toBeInTheDocument();
  });
});

describe("ToolsTab", () => {
  it("shows required tools with availability and the registry", () => {
    render(
      <ToolsTab
        error={null}
        required={[
          { step_number: 1, tool_name: "monitoring", operation: "check_sql", status: "AVAILABLE", missing_scopes: [], message: "ok" },
          { step_number: 2, tool_name: "winrm_jea", operation: "restart_service", status: "TOOL_MISSING", missing_scopes: [], message: "No adapter is installed" },
        ]}
        registry={[
          {
            tool_name: "winrm_jea", version: "1.0.0", description: "Windows via JEA", installed: false, healthy: false,
            operations: [{ name: "restart_service", read_only: false, base_risk: 3, required_scopes: ["service.restart"], authorised: false }],
          },
        ]}
      />,
    );
    expect(screen.getByText("TOOL_MISSING", { selector: "td .badge" })).toHaveClass("badge-bad");
    expect(screen.getByText("changes state")).toBeInTheDocument();
    expect(screen.getByText("L3")).toBeInTheDocument();
  });

  it("explains when there is no plan yet", () => {
    render(<ToolsTab error={null} required={[]} registry={[]} />);
    expect(screen.getByText(/No plan yet/)).toBeInTheDocument();
  });
});

describe("AgentMonitor", () => {
  it("shows per-agent numbers and flags unpriced cost", () => {
    render(
      <AgentMonitor
        error={null}
        data={{
          agents: [{
            agent: "a5_executor", status: "ERROR", current_task: null, calls: 0, latency_ms_last: 120, latency_ms_avg: 100,
            tokens_in: 0, tokens_out: 0, cost_usd: 0, cost_complete: false, tool_calls: 4, retries: 3, last_error: "BACKUP_JOB_FAILED",
          }],
          totals: { tokens_in: 0, tokens_out: 0, cost_usd: 0, cost_complete: false, tool_calls: 4, retries: 3 },
        }}
      />,
    );
    const card = screen.getByRole("article", { name: "a5_executor" });
    expect(within(card).getByText("BACKUP_JOB_FAILED")).toHaveClass("error-text");
    expect(within(card).getByText(/some models unpriced/)).toBeInTheDocument();
    expect(screen.getByText(/4 tool calls, 3 retries/)).toBeInTheDocument();
  });
});

describe("ResultPopup", () => {
  it("says Resolved on success", () => {
    render(<ResultPopup issue={issue({ final_status: "SUCCESS", next_action: "Close the incident." })} onClose={() => undefined} />);
    expect(screen.getByRole("dialog")).toHaveTextContent("INC-2041: Resolved");
    expect(screen.queryByText("Why")).not.toBeInTheDocument();
  });

  it("says Stopped with reasons and next step, and closes on Escape", () => {
    const onClose = vi.fn();
    render(
      <ResultPopup
        issue={issue({ final_status: "FAILED", reasons: ["STEP_2_FAILED:RETRIES_EXHAUSTED"], next_action: "Escalate to the backup team." })}
        onClose={onClose}
      />,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("Stopped: failed");
    expect(dialog).toHaveTextContent("STEP_2_FAILED:RETRIES_EXHAUSTED");
    expect(dialog).toHaveTextContent("Escalate to the backup team.");
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalled();
  });
});

describe("LoginGate", () => {
  it("rejects text that is not a token and accepts a JWT-shaped one", async () => {
    const onToken = vi.fn();
    render(<LoginGate onToken={onToken} />);
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: "hello" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(screen.getByRole("alert")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Access token"), { target: { value: " aaa.bbb.ccc " } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(onToken).toHaveBeenCalledWith("aaa.bbb.ccc"));
  });
});
