import type { RuleEvaluation } from "@/types/activity-detail";

export interface PulseComponent {
  baseline: number;
  now: number;
  change: number;
  as_of: string;
  direction: number;
  level: number;
  ask?: number | null;
  mark?: number | null;
}

export interface IntradayPulse {
  state: "improving" | "deteriorating" | "unchanged" | "mixed" | "unavailable";
  level: number;
  activity_id?: string;
  baseline_at?: string;
  components: Record<string, PulseComponent>;
}

export interface RecentActivityRef {
  activity?: string;
  timestamp?: string;
  id?: string;
  reason?: string;
}

export interface AgentRow {
  key: string;
  symbol: string;
  position_id?: string | null;
  account_id?: string | null;
  contract_id?: string | null;
  instrument_id?: string | null;
  is_paper?: boolean;
  display: string;
  underlying_price?: number | null;
  recent_activities?: RecentActivityRef[];
  risk_flags?: string[];
  paused?: boolean;
  paused_until?: string | null;
  // position monitor
  dte?: number | null;
  moneyness?: string | null;
  assignment_risk?: string | null;
  delta?: number | null;
  strike_pct?: number | null;
  option_type?: string;
  dps_score?: number | null;
  dps_score_smoothed?: number | null;
  dps_delta_1d?: number | null;
  dps_gap_warning?: boolean | null;
  dps_gap_cross_detected?: boolean | null;
  dps_gap_distance_trend?: "widening" | "narrowing" | null;
  pnl_pct?: number | null;
  pulse?: IntradayPulse | null;
  // buy tracker
  entry_zone?: string | null;
  technical_triggers?: string[];
  // watchlist agents
  strike?: number | string | null;
  expiration?: string | null;
  premium?: number | null;
  recommendation_source?: "agent" | "alpha" | null;
  [k: string]: unknown;
}

export interface AgentTable {
  key: string;
  label: string;
  rows: AgentRow[];
  enabled?: boolean;
  totals?: { today: number; week: number; month: number; total: number };
  is_position_monitor: boolean;
  last_update_ts?: string;
}

export interface AgentTypeMeta {
  label: string;
  [k: string]: unknown;
}

export interface SupervisorView {
  challenge_strength?: string;
  one_liner?: string;
  [k: string]: unknown;
}

export interface AlphaView {
  opportunity_strength?: string;
  one_liner?: string;
  [k: string]: unknown;
}

export interface ActivityItem {
  id?: string;
  symbol?: string;
  _agent_label?: string;
  _agent_key?: string;
  activity?: string;
  decision?: string;
  confidence?: number | string;
  strike?: number | string;
  expiration?: string;
  risk_rating?: number | null;
  assignment_risk?: string | null;
  waiting_for?: string | null;
  is_alert?: boolean;
  data_error?: boolean;
  supervisor_view?: SupervisorView | null;
  alpha_view?: AlphaView | null;
  rule_evaluation?: RuleEvaluation | null;
  timestamp?: string;
  created_at?: string;
  // Contract validation fields
  run_id?: string | null;
  validation_status?: "approved" | "review_incomplete" | "error" | null;
  validation_source?: "best_options" | "options_screener" | null;
  [k: string]: unknown;
}

export interface GrandTotals {
  today: number;
  week: number;
  month: number;
  total: number;
}

export interface DashboardData {
  agent_tables?: AgentTable[];
  agent_types?: Record<string, AgentTypeMeta>;
  grand_totals?: GrandTotals;
  symbol_count?: number;
  position_count?: number;
  total_call_exposure?: number;
  total_put_exposure?: number;
  open_roc_annualized?: number;
  activity?: ActivityItem[];
  market_open?: boolean;
  error?: string;
}

export type DashboardRunState = "running" | "succeeded" | "failed";

export interface DashboardRunStatus {
  run_id: string | null;
  agent_type: string;
  symbol: string | null;
  status: DashboardRunState | null;
  started_at: string | null;
  completed_at: string | null;
  error: string | null;
  last_run?: string | null;
}

export interface DashboardStatusPayload {
  agents?: Record<string, string | null>;
  agent_statuses?: Record<string, DashboardRunStatus>;
  runs?: Record<string, DashboardRunStatus>;
  monitor_agent_enabled?: Record<string, boolean>;
  disabled_monitor_agents?: string[];
  latest_activity?: string | null;
  pulse_signature?: string | null;
}
