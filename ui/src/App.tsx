import { useCallback, useMemo, useState } from "react";
import { createApi, type Api } from "./api/client";
import { AgentMonitor } from "./components/AgentMonitor";
import { AuditTab } from "./components/AuditTab";
import { IssueList } from "./components/IssueList";
import { LiveTerminal } from "./components/LiveTerminal";
import { LoginGate } from "./components/LoginGate";
import { ResultPopup } from "./components/ResultPopup";
import { StateStrip } from "./components/StateStrip";
import { ToolsTab } from "./components/ToolsTab";
import { TrackAPanel } from "./components/TrackAPanel";
import { useEventStream, usePolling } from "./hooks";

const TOKEN_KEY = "elone.console.token";

const TABS = [
  { id: "terminal", label: "Live terminal" },
  { id: "plan", label: "Execution plan", trackA: true },
  { id: "tools", label: "Tools" },
  { id: "audit", label: "Audit trail" },
  { id: "report", label: "Report", trackA: true },
  { id: "autonomy", label: "Autonomy", trackA: true },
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
  const stream = useEventStream(issueId ? api.streamUrl(issueId) : null, api.token);

  const verify = useCallback(() => api.verifyChain(issueId as string), [api, issueId]);
  const showPopup = useMemo(
    () => Boolean(issue?.final_status && !dismissed.has(issue.issue_id)),
    [issue, dismissed],
  );

  return (
    <div className="console">
      <header className="topbar">
        <h1>SOP Execution Console</h1>
        <span className="muted">{issue ? `${issue.issue_id} · ${issue.sop_id ?? "no SOP"} · ${issue.mode ?? "mode not set"}` : ""}</span>
        <button type="button" className="ghost" onClick={onSignOut}>
          Sign out
        </button>
      </header>

      <IssueList issues={issues.data} error={issues.error} selected={issueId} onSelect={setSelected} />

      <main className="centre">
        <StateStrip state={issue?.state ?? null} />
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
            </button>
          ))}
        </div>
        <div role="tabpanel" className="tab-panel">
          {!issueId && <p className="muted">Select an issue.</p>}
          {issueId && tab === "terminal" && (
            <LiveTerminal items={stream.items} status={stream.status} missedEvents={stream.missedEvents} />
          )}
          {issueId && tab === "tools" && (
            <ToolsTab required={required.data} registry={registry.data} error={registry.error ?? required.error} />
          )}
          {issueId && tab === "audit" && <AuditTab events={audit.data} error={audit.error} onVerify={verify} />}
          {issueId && TABS.find((t) => t.id === tab && "trackA" in t) && (
            <TrackAPanel name={TABS.find((t) => t.id === tab)!.label} />
          )}
        </div>
      </main>

      <AgentMonitor data={monitor.data} error={monitor.error} />

      {showPopup && issue && (
        <ResultPopup issue={issue} onClose={() => setDismissed((prev) => new Set(prev).add(issue.issue_id))} />
      )}
    </div>
  );
}
