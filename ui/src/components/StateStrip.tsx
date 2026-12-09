// The run state machine (contracts/state.py). Every run is in exactly one of these states.
export const PIPELINE = [
  "RECEIVED",
  "TRIAGED",
  "PLANNED",
  "POLICY_EVALUATED",
  "AWAITING_APPROVAL",
  "EXECUTING",
  "VERIFYING",
  "COMPLETED",
] as const;

export const STOP_STATES = [
  "STOPPED_KILL_SWITCH",
  "STOPPED_SECURITY_BLOCKED",
  "STOPPED_REJECTED",
  "STOPPED_BUDGET_EXCEEDED",
  "NEEDS_HUMAN",
] as const;

const label = (state: string) => state.replace(/^STOPPED_/, "").replace(/_/g, " ").toLowerCase();

export function StateStrip({ state }: { state: string | null }) {
  const index = PIPELINE.indexOf(state as (typeof PIPELINE)[number]);
  const stopped = STOP_STATES.includes(state as (typeof STOP_STATES)[number]);
  return (
    <div className="state-strip" aria-label="Run state">
      <ol className="pipeline">
        {PIPELINE.map((s, i) => {
          const status = s === state ? "current" : index >= 0 && i < index ? "done" : "todo";
          return (
            <li key={s} className={`state state-${status}`} aria-current={s === state ? "step" : undefined}>
              {label(s)}
            </li>
          );
        })}
      </ol>
      {stopped && (
        <ol className="stops" aria-label="Stop states">
          {STOP_STATES.map((s) => (
            <li
              key={s}
              className={`state state-stop${s === state ? " state-current" : ""}`}
              aria-current={s === state ? "step" : undefined}
            >
              {label(s)}
            </li>
          ))}
        </ol>
      )}
      {state && !stopped && index < 0 && state !== "PAUSED" && <p className="muted">Unknown state: {state}</p>}
      {state === "PAUSED" && <span className="badge badge-warn">PAUSED</span>}
    </div>
  );
}
