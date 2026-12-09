// Shapes returned by the engine API. They mirror the Pydantic models in contracts/ and api/.

export type EventStatus = "STARTED" | "SUCCEEDED" | "FAILED" | "BLOCKED" | "WARNING" | "INFO";

export interface EngineEvent {
  event_id: string;
  tenant_id: string;
  issue_id: string;
  agent: string;
  event_type: string;
  status: EventStatus;
  message: string;
  step_number: number | null;
  duration_ms: number | null;
  retry: number | null;
  evidence_id: string | null;
  timestamp: string;
}

export interface StreamItem {
  seq: number;
  event: EngineEvent;
}

export interface IssueSummary {
  issue_id: string;
  tenant_id: string;
  title: string;
  priority: "P1" | "P2" | "P3" | "P4";
  sop_id: string | null;
  mode: string | null;
  state: string;
  steps_total: number;
  steps_done: number;
  final_status: string | null;
  next_action: string | null;
  reasons: string[];
  updated_at: string;
}

export interface ToolOperationRow {
  name: string;
  read_only: boolean;
  base_risk: number;
  required_scopes: string[];
  authorised: boolean;
}

export interface ToolRow {
  tool_name: string;
  version: string;
  description: string;
  installed: boolean;
  healthy: boolean;
  operations: ToolOperationRow[];
}

export interface RequiredTool {
  step_number: number;
  tool_name: string;
  operation: string;
  status: string;
  missing_scopes: string[];
  message: string;
}

export interface AuditEventRow {
  sequence_number: number;
  event_id: string;
  event_type: string;
  issue_id: string;
  tenant_id: string;
  timestamp: string;
  actor: string;
  payload: Record<string, unknown>;
  previous_event_hash: string;
  event_hash: string;
}

export interface ChainVerification {
  tenant_id: string;
  issue_id: string;
  valid: boolean;
  events_checked: number;
  head_hash: string | null;
  first_bad_sequence: number | null;
  reason: string | null;
}

export interface AgentStats {
  agent: string;
  status: "IDLE" | "WORKING" | "ERROR";
  current_task: string | null;
  calls: number;
  latency_ms_total?: number;
  latency_ms_last: number | null;
  latency_ms_avg: number | null;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  cost_complete: boolean;
  tool_calls: number;
  retries: number;
  last_error: string | null;
}

export interface EvidenceRecord {
  evidence_id: string;
  tenant_id: string;
  issue_id: string;
  step_number: number | null;
  invocation_id: string | null;
  kind: string;
  content: Record<string, unknown>;
  content_sha256: string;
  truncated: boolean;
  captured_at: string;
}

export interface MonitorData {
  agents: AgentStats[];
  totals: {
    tokens_in: number;
    tokens_out: number;
    cost_usd: number;
    cost_complete: boolean;
    tool_calls: number;
    retries: number;
  };
}

export interface ExecutionStep {
  step_number: number;
  title: string;
  tool_name: string;
  operation: string;
  parameters: Record<string, unknown>;
  risk_level: number;
  rollback_step: Record<string, unknown> | null;
  timeout_seconds: number;
  requires_approval: boolean;
  step_type?: string;
  execute_if?: string | null;
  parse_instruction?: string | null;
}

export interface ExecutionPlan {
  issue_id: string;
  sop: { sop_id: string; version: string; title: string; classification: string; canonical_hash: string };
  steps: ExecutionStep[];
  plan_hash: string;
  created_at: string;
}

export interface CurrentUser {
  user_id: string;
  tenant_id: string;
  roles: string[];
  clearance: number;
}

export interface ApprovalRequest {
  request_id: string;
  plan_hash: string;
  step_numbers: number[];
  risk_level: number;
  requester_id: string;
  required_clearance: string;
  created_at: string;
  expires_at: string;
}

export interface ApprovalRecord {
  request_id: string;
  status: string;
  approver_ids: string[];
  rejection_reason: string | null;
  decided_at: string | null;
}

export interface PlanApprovalsData {
  issue_id: string;
  plan_hash: string;
  request: ApprovalRequest;
  record: ApprovalRecord | null;
  is_authorized: boolean;
}

export interface AutonomyScorecardRow {
  sop_id: string;
  environment: string;
  consecutive_successes: number;
  total_runs: number;
  successful_runs: number;
  failed_runs: number;
  is_qualified: boolean;
  is_promoted: boolean;
  promotion_approvers: string[];
  active_mode: string;
}

export interface ScorecardsData {
  qualification_threshold: number;
  scorecards: AutonomyScorecardRow[];
}

export interface RunReport {
  issue_id: string;
  tenant_id: string;
  sop_id: string | null;
  sop_version: string | null;
  plan_hash: string | null;
  final_status: string;
  summary: string;
  summary_source: string;
  next_action: string;
  escalate: boolean;
  reasons: string[];
  steps: {
    step_number: number;
    title: string;
    action: string;
    risk_level: number;
    status: string;
    attempts: number;
    error_code?: string | null;
    message?: string;
    verification: string;
    verification_summary: string | null;
    evidence: { evidence_id: string; kind: string }[];
  }[];
  approvals: { event_type: string; actor: string; at: string; details: Record<string, unknown> }[];
  audit_events: number;
  audit_chain_valid: boolean;
  audit_chain_problem: string | null;
  evidence_complete: boolean;
}
