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
