import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createApi, type Api } from "./api/client";
import type { EvidenceRecord } from "./api/types";
import { AgentMonitor } from "./components/AgentMonitor";
import { AuditTab } from "./components/AuditTab";
import { AutonomyTab } from "./components/AutonomyTab";
import { Badge } from "./components/Badge";
import { EvidenceModal } from "./components/EvidenceModal";
import { ExecutionPlanTab } from "./components/ExecutionPlanTab";
import { IssueList } from "./components/IssueList";
import { LiveTerminal } from "./components/LiveTerminal";
import { LoginGate } from "./components/LoginGate";
import { ReportTab } from "./components/ReportTab";
import { ResultPopup } from "./components/ResultPopup";
import { RunControls } from "./components/RunControls";
import { StateStrip } from "./components/StateStrip";
import { ToolsTab } from "./components/ToolsTab";
import { decodeTokenUser, getApprovalEligibility, roleLabel } from "./format";
import { useEventStream, usePolling } from "./hooks";

const TOKEN_KEY = "elone.console.token";
const THEME_KEY = "elone-theme";

function readTheme(): "dark" | "light" {
  try {
    const t = localStorage.getItem(THEME_KEY);
    if (t === "light" || t === "dark") return t;
  } catch { /* ignore */ }
  return "dark";
}

const TABS = [
  { id: "terminal", label: "Live terminal" },
  { id: "plan", label: "Execution plan", trackA: true },
  { id: "tools", label: "Tools" },
  { id: "audit", label: "Audit trail" },
  { id: "report", label: "Report", trackA: true },
  { id: "autonomy", label: "Autonomy", trackA: true },
  { id: "how", label: "How it works" },
] as const;
type TabId = (typeof TABS)[number]["id"];

function readToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null; // Storage blocked: the user signs in again
  }
}

function writeToken(token: string | null) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch (err) {
    console.warn("Session storage unavailable", err);
  }
}

export function App({ apiFactory = createApi }: { apiFactory?: (token: string) => Api }) {
  const [token, setToken] = useState<string | null>(readToken);
  const signIn = (t: string) => {
    writeToken(t);
    setToken(t);
  };
  const signOut = () => {
    writeToken(null);
    setToken(null);
  };
  const api = useMemo(() => (token ? apiFactory(token) : null), [token, apiFactory]);
  if (!api) return <LoginGate onToken={signIn} />;
  return <Console api={api} onSignOut={signOut} />;
}

export function Console({ api, onSignOut }: { api: Api; onSignOut: () => void }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [tab, setTab] = useState<TabId>("terminal");
  const [dismissed, setDismissed] = useState<Set<string>>(new Set());
  const [livePopupIssueId, setLivePopupIssueId] = useState<string | null>(null);
  const [theme, setTheme] = useState<"dark" | "light">(readTheme);
  const prevFinalStatusRef = useRef<Map<string, string | null>>(new Map());
  const activeRunsRef = useRef<Set<string>>(new Set());

  const [evdId, setEvdId] = useState<string | null>(null);
  const [evdRecord, setEvdRecord] = useState<EvidenceRecord | null>(null);
  const [evdLoading, setEvdLoading] = useState(false);
  const [evdError, setEvdError] = useState<string | null>(null);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => {
      const next = prev === "dark" ? "light" : "dark";
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch { /* ignore */ }
      if (typeof document !== "undefined") {
        document.documentElement.setAttribute("data-theme", next);
      }
      return next;
    });
  }, []);

  const inspectEvidence = useCallback(async (id: string) => {
    setEvdId(id);
    setEvdRecord(null);
    setEvdError(null);
    if (!api.getEvidence) {
      setEvdError("Evidence lookup API is not configured.");
      return;
    }
    setEvdLoading(true);
    try {
      const rec = await api.getEvidence(id);
      setEvdRecord(rec);
    } catch (err) {
      setEvdError(err instanceof Error ? err.message : String(err));
    } finally {
      setEvdLoading(false);
    }
  }, [api]);

  const closeEvidence = useCallback(() => {
    setEvdId(null);
    setEvdRecord(null);
    setEvdError(null);
  }, []);

  const issues = usePolling(api.listIssues, 2000, "issues");
  const issueId = selected ?? issues.data?.[0]?.issue_id ?? null;
  const issue = issues.data?.find((i) => i.issue_id === issueId) ?? null;

  const monitor = usePolling(issueId ? () => api.monitor(issueId) : null, 2000, `monitor-${issueId}`);
  const registry = usePolling(tab === "tools" ? api.tools : null, 5000, `tools-${tab}`);
  const required = usePolling(
    tab === "tools" && issueId ? () => api.requiredTools(issueId) : null,
    5000,
    `required-${issueId}-${tab}`,
  );
  const audit = usePolling(
    tab === "audit" && issueId ? () => api.auditEvents(issueId) : null,
    3000,
    `audit-${issueId}-${tab}`,
  );
  const plan = usePolling(tab === "plan" && issueId && api.getPlan ? () => api.getPlan(issueId) : null, 3000, `plan-${issueId}-${tab}`);
  const shouldPollApprovals = Boolean(issueId && (tab === "plan" || issue?.state === "AWAITING_APPROVAL"));
  const approvals = usePolling(shouldPollApprovals ? () => api.getApprovals(issueId!) : null, 3000, `appr-${issueId}-${shouldPollApprovals}`);
  const currentUser = useMemo(() => decodeTokenUser(api.token), [api.token]);
  const approvalEligibility = useMemo(
    () => getApprovalEligibility(currentUser, approvals.data),
    [currentUser, approvals.data],
  );
  const report = usePolling(tab === "report" && issueId && api.getReport ? () => api.getReport(issueId) : null, 4000, `rep-${issueId}-${tab}`);
  const scorecards = usePolling(tab === "autonomy" && api.scorecards ? () => api.scorecards() : null, 4000, `auto-${tab}`);
  const killSwitch = usePolling(api.killSwitchStatus ? () => api.killSwitchStatus() : null, 3000, "kill-switch");
  const stream = useEventStream(issueId ? api.streamUrl(issueId) : null, api.token);

  const lastStreamCountRef = useRef(0);

  const markActiveRun = useCallback((id: string) => {
    if (!id) return;
    prevFinalStatusRef.current.delete(id);
    activeRunsRef.current.add(id);
    setDismissed((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, []);

  useEffect(() => {
    const list = issues.data;
    if (!list) return;
    const prevMap = prevFinalStatusRef.current;
    for (const item of list) {
      const hadPrev = prevMap.has(item.issue_id);
      const prevFinal = prevMap.get(item.issue_id) ?? null;
      const currFinal = item.final_status ?? null;
      if (currFinal !== null) {
        const becameFinishedLive = hadPrev && prevFinal === null;
        const finishedSessionRun = !hadPrev && activeRunsRef.current.has(item.issue_id);
        if ((becameFinishedLive || finishedSessionRun) && !dismissed.has(item.issue_id)) {
          activeRunsRef.current.delete(item.issue_id);
          setLivePopupIssueId(item.issue_id);
        }
      }
      prevMap.set(item.issue_id, currFinal);
    }
  }, [issues.data, dismissed]);

  useEffect(() => {
    const count = stream.items.length;
    if (count === 0) {
      lastStreamCountRef.current = 0;
      return;
    }
    if (count > lastStreamCountRef.current) {
      lastStreamCountRef.current = count;
      issues.refresh();
      monitor.refresh();
      if (tab === "audit") audit.refresh();
      if (tab === "plan") approvals.refresh();
    }
  }, [stream.items.length, tab, issues.refresh, monitor.refresh, audit.refresh, approvals.refresh]);

  const verify = useCallback(() => api.verifyChain(issueId as string), [api, issueId]);
  const approve = useCallback(async (h: string, c?: string) => {
    const res = await api.approvePlan(issueId!, h, c);
    if (res.is_authorized && api.resumeRun) {
      markActiveRun(issueId!);
      setTab("terminal");
      try {
        await api.resumeRun(issueId!, true);
      } catch (err) {
        console.warn("Resume after approval deferred", err);
      }
    }
    approvals.refresh();
    issues.refresh();
    monitor.refresh();
  }, [api, issueId, approvals, issues, monitor, markActiveRun]);
  const reject = useCallback(async (h: string, r: string) => { await api.rejectPlan(issueId!, h, r); approvals.refresh(); issues.refresh(); }, [api, issueId, approvals, issues]);
  const promote = useCallback(async (s: string, e: string) => { const res = await api.promoteAutonomy(s, e); scorecards.refresh(); return res; }, [api, scorecards]);
  const refreshControls = useCallback(() => {
    issues.refresh();
    killSwitch.refresh();
  }, [issues, killSwitch]);
  const popupIssue = useMemo(() => {
    if (!livePopupIssueId || dismissed.has(livePopupIssueId)) return null;
    return issues.data?.find((i) => i.issue_id === livePopupIssueId && Boolean(i.final_status)) ?? null;
  }, [issues.data, livePopupIssueId, dismissed]);

  return (
    <div className="console">
      <header className="topbar">
        <div className="brand-lockup">
          <div className="brand-logo-badge" aria-hidden="true">E</div>
          <div className="brand-title-col">
            <h1>
              SOP Execution Console <span className="brand-tag">EXECUTION</span>
            </h1>
            <span className="muted" style={{ fontSize: 11.5 }}>
              Governance Hub · Safe + Live Automation
            </span>
          </div>
        </div>
        <div className="top-chips">
          <span className="top-pill">Source <b>Governance Hub</b></span>
          {issue && <span className="top-pill">State <b>{issue.state}</b></span>}
        </div>
        <div className="top-actions">
          {currentUser && (
            <div
              className={`user-pill${currentUser.clearance >= 4 ? " user-pill-elevated" : ""}`}
              aria-label="Signed in user"
              title={`User: ${currentUser.user_id} | Roles: ${roleLabel(currentUser.roles)} | Clearance: L${currentUser.clearance} | Tenant: ${currentUser.tenant_id}`}
            >
              <span className="user-pill-id mono">{currentUser.user_id}</span>
              <span className="user-pill-role">{roleLabel(currentUser.roles)}</span>
              <span className="user-pill-lvl mono">L{currentUser.clearance}</span>
            </div>
          )}
          <button type="button" className="ghost" aria-label="Toggle theme" onClick={toggleTheme}>
            {theme === "dark" ? "Light theme" : "Dark theme"}
          </button>
          <button type="button" className="ghost" onClick={onSignOut}>
            Sign out
          </button>
        </div>
      </header>

      <IssueList issues={issues.data} error={issues.error} selected={issueId} onSelect={setSelected} />

      <main className="centre">
        <RunControls
          api={api}
          issueId={issueId}
          issueTitle={issue?.title ?? null}
          issueState={issue?.state ?? null}
          currentMode={issue?.mode ?? null}
          killSwitchEngaged={killSwitch.data?.engaged}
          onSelectIssue={setSelected}
          onTrackRun={markActiveRun}
          onRefresh={refreshControls}
        >
          {issue && (
            <div className="issue-header-bar">
              <div className="issue-header-top">
                <h2 className="issue-headline">
                  <span className="mono">{issue.issue_id}</span> · {issue.title}
                </h2>
                <Badge value={issue.final_status ?? issue.state} />
              </div>
              <div className="issue-header-sub">
                <span className={`priority priority-${issue.priority}`}>{issue.priority}</span>
                <span className="mono">{issue.sop_id ?? "No SOP matched yet"}</span>
                <span>· Mode <b>{issue.mode ?? "SUPERVISED"}</b></span>
                {issue.steps_total > 0 && <span className="mono">· {issue.steps_done}/{issue.steps_total} done</span>}
              </div>
            </div>
          )}

          <StateStrip state={issue?.state ?? null} />

          {issue && ["TRIAGED", "PLANNED", "POLICY_EVALUATED", "EXECUTING", "VERIFYING"].includes(issue.state) && (
            <div className="live-run-banner" role="status" aria-label="Live execution status">
              <span>
                <span className="live-dot" aria-hidden="true" />{" "}
                <strong>Execution Running:</strong> <span className="mono">{issue.issue_id}</span> is in{" "}
                <code className="mono">{issue.state}</code>
                {issue.steps_total > 0 ? ` (${issue.steps_done}/${issue.steps_total} steps)` : ""}
                {stream.items.length > 0
                  ? ` · ${stream.items[stream.items.length - 1].event.message}`
                  : " — streaming live steps & retries…"}
              </span>
              {tab !== "terminal" && (
                <button type="button" className="ghost" onClick={() => setTab("terminal")}>
                  Open Live Terminal
                </button>
              )}
            </div>
          )}

          {issue?.state === "AWAITING_APPROVAL" && tab !== "plan" && (
            !approvals.data ? (
              <div className="gate-banner gate-banner-waiting" role="status" aria-label="Approval gate banner">
                <span>
                  <strong>Approval Gate:</strong> {issue.issue_id} paused at <code className="mono">AWAITING_APPROVAL</code>. Checking approval eligibility…
                </span>
                <button type="button" className="ghost" onClick={() => setTab("plan")}>
                  View Execution Plan
                </button>
              </div>
            ) : !approvalEligibility.canApprove ? (
              <div className="gate-banner gate-banner-waiting" role="status" aria-label="Approval gate banner">
                <span>
                  <strong>Waiting for Approval:</strong> {issue.issue_id} paused at <code className="mono">AWAITING_APPROVAL</code>.{" "}
                  {approvalEligibility.message ?? `Requested by ${approvals.data.request.requester_id} — awaiting peer approval.`}
                </span>
                <button type="button" className="ghost" onClick={() => setTab("plan")}>
                  View Execution Plan
                </button>
              </div>
            ) : (
              <div className="gate-banner" role="status" aria-label="Approval gate banner">
                <span>
                  <strong>Approval Gate:</strong> {issue.issue_id} paused at <code className="mono">AWAITING_APPROVAL</code>
                  {approvals.data.request.requester_id ? ` (requested by ${approvals.data.request.requester_id})` : ""}. Review and approve the compiled plan before tools execute.
                </span>
                <button type="button" className="primary" onClick={() => setTab("plan")}>
                  Review &amp; Approve Plan
                </button>
              </div>
            )
          )}

          <div role="tablist" className="tabs" aria-label="Run views">
            {TABS.map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tab === t.id}
                className={`tab${tab === t.id ? " active" : ""}`}
                onClick={() => setTab(t.id)}
              >
                {t.label}
                {t.id === "plan" && issue?.state === "AWAITING_APPROVAL" && (
                  <span className="tab-dot" aria-hidden="true" />
                )}
              </button>
            ))}
          </div>

          <div role="tabpanel" className="tab-panel">
            {!issueId && tab !== "autonomy" && tab !== "how" && <p className="muted">Select an issue.</p>}
            {issueId && tab === "terminal" && (
              <LiveTerminal
                items={stream.items}
                status={stream.status}
                missedEvents={stream.missedEvents}
                issue={issue}
                onInspectEvidence={inspectEvidence}
              />
            )}
            {issueId && tab === "tools" && (
              <ToolsTab required={required.data} registry={registry.data} error={registry.error ?? required.error} />
            )}
            {issueId && tab === "audit" && (
              <AuditTab events={audit.data} error={audit.error} onVerify={verify} onInspectEvidence={inspectEvidence} />
            )}
            {issueId && tab === "plan" && (
              <ExecutionPlanTab
                plan={plan.data}
                approvals={approvals.data}
                currentUser={currentUser}
                error={plan.error}
                events={stream.items}
                onInspectEvidence={inspectEvidence}
                onApprove={approve}
                onReject={reject}
              />
            )}
            {issueId && tab === "report" && (
              <ReportTab report={report.data} error={report.error} onInspectEvidence={inspectEvidence} />
            )}
            {tab === "autonomy" && <AutonomyTab data={scorecards.data} error={scorecards.error} onPromote={promote} />}
            {tab === "how" && (
              <section className="track-a" aria-label="How it works">
                <h3>Flow &amp; Safety Guarantees</h3>
                <ol>
                  <li><strong>A1 Intake &amp; Hub Verification:</strong> Scans ticket text for injections/secrets, matches a signed Hub SOP (Ed25519 + SHA-256 + clearance check).</li>
                  <li><strong>A2 Planner &amp; A3 Discovery:</strong> Builds an immutable <code className="mono">plan_hash</code> from dual-approved tool bindings and checks CMDB env (<code className="mono">TEST</code> / <code className="mono">PROD</code>) &amp; locks.</li>
                  <li><strong>A4 Policy &amp; A8 Approval Gate:</strong> Elevates <code className="mono">PROD</code> risk +1; enforces separation of duties, role caps, and dual L4 sign-off before execution.</li>
                  <li><strong>A5 Execution &amp; A4 Validator:</strong> Checks Kill Switch &amp; Hub status before mutations, validates each output cleanly, verifies independently, and logs a tamper-evident hash-chained audit report.</li>
                </ol>
              </section>
            )}
          </div>
        </RunControls>
      </main>

      <AgentMonitor data={monitor.data} error={monitor.error} />

      {popupIssue && (
        <ResultPopup
          issue={popupIssue}
          onClose={() => {
            setDismissed((prev) => new Set(prev).add(popupIssue.issue_id));
            setLivePopupIssueId((cur) => (cur === popupIssue.issue_id ? null : cur));
          }}
          onInspectReport={() => {
            setSelected(popupIssue.issue_id);
            setTab("report");
          }}
        />
      )}

      <EvidenceModal
        evidenceId={evdId}
        record={evdRecord}
        loading={evdLoading}
        error={evdError}
        onClose={closeEvidence}
      />
    </div>
  );
}
