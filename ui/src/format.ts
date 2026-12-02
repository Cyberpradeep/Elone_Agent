/** The engine sends UTC timestamps without a zone suffix; read them as UTC. */
export function parseUtc(timestamp: string): Date {
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(timestamp) ? timestamp : `${timestamp}Z`);
}

export function timeOfDay(timestamp: string): string {
  const date = parseUtc(timestamp);
  return Number.isNaN(date.getTime()) ? "--:--:--" : date.toLocaleTimeString([], { hour12: false });
}

export function shortHash(hash: string | null | undefined): string {
  return hash ? `${hash.slice(0, 10)}…` : "—";
}

export function money(value: number, complete: boolean): string {
  return complete ? `$${value.toFixed(4)}` : `≥ $${value.toFixed(4)} (some models unpriced)`;
}

/** Maps any engine status word to one of the badge tones in styles.css. */
export function tone(status: string | null | undefined): "ok" | "bad" | "warn" | "info" | "muted" {
  switch (status) {
    case "SUCCEEDED":
    case "SUCCESS":
    case "COMPLETED":
    case "AVAILABLE":
    case "PASSED":
    case "IDLE":
      return "ok";
    case "FAILED":
    case "ERROR":
    case "BLOCKED":
    case "STOPPED_SECURITY_BLOCKED":
    case "STOPPED_REJECTED":
    case "TOOL_MISSING":
    case "TOOL_DISCONNECTED":
    case "TOOL_NOT_AUTHORISED":
    case "UNREGISTERED_TOOL":
    case "UNREGISTERED_OPERATION":
      return "bad";
    case "WARNING":
    case "NEEDS_HUMAN":
    case "NEEDS_HUMAN_INTERVENTION":
    case "STOPPED":
    case "STOPPED_KILL_SWITCH":
    case "STOPPED_BUDGET_EXCEEDED":
    case "AWAITING_APPROVAL":
      return "warn";
    case "STARTED":
    case "WORKING":
    case "EXECUTING":
    case "VERIFYING":
      return "info";
    default:
      return "muted";
  }
}
