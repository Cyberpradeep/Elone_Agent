import type { CurrentUser, PlanApprovalsData } from "./api/types";

const ROLE_MAX_APPROVAL_RISK: Record<string, number> = {
  requester: 0,
  viewer: 0,
  agent: 0,
  operator: 3,
  process_owner: 3,
  lead_operator: 4,
  security_reviewer: 4,
  security_architect: 4,
  admin: 4,
};

export function roleLabel(roles: string[]): string {
  return roles.length > 0 ? roles.join(", ") : "no role";
}

/** Decode user identity claims from a JWT payload for UI display/hints (server still enforces auth). */
export function decodeTokenUser(token: string | null | undefined): CurrentUser | null {
  if (!token) return null;
  const parts = token.trim().split(".");
  if (parts.length !== 3 || !parts[1]) return null;
  try {
    const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = b64.padEnd(b64.length + ((4 - (b64.length % 4)) % 4), "=");
    const json = atob(padded);
    const payload = JSON.parse(json) as Record<string, unknown>;
    if (typeof payload.sub !== "string" || payload.sub.trim().length === 0) return null;
    const roles = Array.isArray(payload.roles) ? payload.roles.map((r) => String(r)) : [];
    const clearance = typeof payload.clearance === "number" && Number.isFinite(payload.clearance)
      ? payload.clearance
      : 1;
    return {
      user_id: payload.sub,
      tenant_id: typeof payload.tenant_id === "string" ? payload.tenant_id : "unknown",
      roles,
      clearance,
    };
  } catch {
    return null;
  }
}

export interface ApprovalEligibility {
  canApprove: boolean;
  reasonCode: "AUTHORIZED" | "TERMINAL" | "SELF_REQUESTER" | "ALREADY_SIGNED" | "ROLE_LIMIT" | "ELIGIBLE";
  message: string | null;
}

/** Determine whether the signed-in user may approve a pending plan according to server rules. */
export function getApprovalEligibility(
  user: CurrentUser | null | undefined,
  data: PlanApprovalsData | null | undefined,
): ApprovalEligibility {
  if (!data) return { canApprove: false, reasonCode: "TERMINAL", message: null };
  const { request: req, record, is_authorized } = data;

  if (is_authorized || record?.status === "APPROVED") {
    return { canApprove: false, reasonCode: "AUTHORIZED", message: null };
  }
  if (record?.status === "REJECTED" || record?.status === "EXPIRED" || record?.status === "INVALIDATED") {
    return {
      canApprove: false,
      reasonCode: "TERMINAL",
      message: record.rejection_reason
        ? `Request ${record.status.toLowerCase()}: ${record.rejection_reason}`
        : `Approval request is ${record.status}.`,
    };
  }
  if (!user) {
    return { canApprove: true, reasonCode: "ELIGIBLE", message: null };
  }
  if (user.user_id === req.requester_id) {
    const neededRole = req.risk_level >= 4 ? "lead_operator or security_reviewer (L4)" : "another eligible operator";
    return {
      canApprove: false,
      reasonCode: "SELF_REQUESTER",
      message: `Waiting for peer approval — requested by ${req.requester_id}. You cannot approve your own execution plan; sign in as ${neededRole}.`,
    };
  }
  if (record?.approver_ids?.includes(user.user_id)) {
    const needed = req.risk_level >= 4 ? 2 : 1;
    return {
      canApprove: false,
      reasonCode: "ALREADY_SIGNED",
      message: `You already signed (${record.approver_ids.length}/${needed}) — waiting for a second distinct L4 approver.`,
    };
  }

  const normalizedRoles = user.roles.map((r) => r.trim().toLowerCase()).filter(Boolean);
  const maxRisk = normalizedRoles.reduce((best, r) => Math.max(best, ROLE_MAX_APPROVAL_RISK[r] ?? 0), 0);
  if (normalizedRoles.includes("agent") || maxRisk < req.risk_level) {
    const neededRole = req.risk_level >= 4 ? "lead_operator or security_reviewer (L4)" : "operator / lead_operator / security_reviewer";
    return {
      canApprove: false,
      reasonCode: "ROLE_LIMIT",
      message: `Waiting for eligible approval — ${user.user_id} (${roleLabel(user.roles)}, L${user.clearance}) cannot approve Risk L${req.risk_level}. Requires ${neededRole}.`,
    };
  }
  return { canApprove: true, reasonCode: "ELIGIBLE", message: null };
}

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
