import type { IssueSummary } from "../api/types";

export const issue = (over: Partial<IssueSummary> = {}): IssueSummary => ({
  issue_id: "INC-2041",
  tenant_id: "tenant-northwind",
  title: "Print spooler stopped",
  priority: "P2",
  sop_id: "SOP-WIN-014",
  mode: "SUPERVISED",
  state: "EXECUTING",
  steps_total: 3,
  steps_done: 1,
  final_status: null,
  next_action: null,
  reasons: [],
  updated_at: "2026-11-24T09:00:00",
  ...over,
});
