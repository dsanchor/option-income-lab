export type ProjectionScenario = {
  years: number; invested: number; cash: number; monthly_contribution: number;
  contribution_growth: number; appreciation: number; dividend_income: number;
  new_purchase_yield: number; dividend_growth: number; tax_drag: number; options_income: number; options_growth: number;
  dividend_reinvest: number; options_reinvest: number; inflation: number;
};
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
  fx: number | null; provider_symbol: string | null; annual: Record<string, number>;
  growth: Record<string, number | null>; error: string | null; history_status: "pending" | "loaded" | "error";
};
export type ProjectionReference = {
  as_of: string; holdings: ProjectionHolding[]; history_loaded: boolean;
  history_next_offset: number | null; history_year: number;
  history: Record<string, { cagr: number | null; start_year: number; end_year: number;
    covered_symbols: number; total_symbols: number; covered_shares: number;
    total_shares: number; covered_income_eur: number }>;
};
