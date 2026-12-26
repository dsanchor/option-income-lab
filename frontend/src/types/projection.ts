export type ProjectionScenario = {
  years: number; invested: number; cash: number; monthly_contribution: number;
  contribution_growth: number; appreciation: number; dividend_income: number;
  new_purchase_yield: number; dividend_growth: number; tax_drag: number; options_income: number; options_growth: number;
  dividend_reinvest: number; options_reinvest: number; inflation: number;
};
export type ProjectionField = Exclude<keyof ProjectionScenario, "years">;
export type ProjectionProvenanceStatus = "auto" | "current" | "manual" | "assumed" | "missing";
export type ProjectionFieldProvenance = {
  status: ProjectionProvenanceStatus; detail: string; scopeDependent?: boolean;
};
export type ProjectionProvenance = Record<ProjectionField, ProjectionFieldProvenance>;
export type ProjectionRow = {
  year: number; portfolio: number; invested: number; dividends: number; options: number;
  available: number; monthly_available: number; real_available: number;
  original_income: number; original_base_income: number; organic_growth_income: number;
  contribution_income: number; reinvestment_income: number;
  contributions: number; reinvested: number; appreciation: number;
};
export type ProjectionHolding = {
  security_id: string; ticker: string; quantity: number; cost_eur: number | null;
  value_eur: number | null; price_date: string | null; currency: string | null;
  price_status: string | null; quote_currency: string | null; fx_date: string | null;
  quote_unit: string | null; fx: number | null; provider_symbol: string | null;
  annual: Record<string, number>; annual_close: Record<string, number>;
  dividend_eligible: boolean;
  growth: Record<string, number | null>; error: string | null; history_status: "pending" | "loaded" | "error";
};
export type ProjectionReference = {
  as_of: string; holdings: ProjectionHolding[]; history_loaded: boolean;
  history_next_offset: number | null; history_year: number;
  history: Record<string, ProjectionRateHistory>;
};
export type ProjectionRateHistory = {
  cagr: number | null; start_year: number; end_year: number;
  covered_symbols: number; total_symbols: number; covered_shares: number; total_shares: number;
  covered_start_value_eur?: number; covered_end_value_eur?: number; covered_income_eur?: number;
};
export type ProjectionScenarioSummary = {
  history: Record<string, ProjectionRateHistory>;
  price_history: Record<string, ProjectionRateHistory>;
  options: {
    start_year: number; end_year: number; annual_income_eur: Record<string, number | null>;
    observed_start_year: number | null; observed_end_year: number | null; covered: boolean;
    average_income_eur: number | null; growth: number | null; no_option_flows: boolean;
    negative_average: boolean; unlinked_movements: number; undated_movements: number;
    invalid_amount_movements: number;
  };
  dividend_deductions: {
    start_year: number; end_year: number; available: boolean; rate: number | null;
    gross_eur: number; net_eur: number; deductions_eur: number; withholding_eur: number;
    fees_and_other_eur: number; cash_dividend_rows: number; invalid_rows: number;
    observed_start_year: number | null; observed_end_year: number | null;
    ledger_window_covered: boolean;
  };
  ledger: {
    observed_start_year: number | null; observed_end_year: number | null;
    movement_count: number; undated_movement_count: number; account_ids: string[];
  };
};
