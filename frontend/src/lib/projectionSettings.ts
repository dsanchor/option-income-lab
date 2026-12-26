import type { ProjectionScenario } from "@/types/projection";

export const projectionDefaults: ProjectionScenario = {
  years: 10, invested: 0, cash: 0, monthly_contribution: 0, contribution_growth: 0,
  appreciation: 0, dividend_income: 0, new_purchase_yield: 0, dividend_growth: 0,
  tax_drag: 0, options_income: 0, options_growth: 0, dividend_reinvest: 0,
  options_reinvest: 0, inflation: 0,
};

const limits: Record<Exclude<keyof ProjectionScenario, "years">, readonly [number, number]> = {
  invested: [0, 1e10], cash: [0, 1e10], monthly_contribution: [0, 1e8],
  contribution_growth: [-1, 1], appreciation: [-1, 1], dividend_income: [0, 1e9],
  new_purchase_yield: [0, 10], dividend_growth: [-1, 10], tax_drag: [0, 1],
  options_income: [0, 1e9], options_growth: [-1, 1], dividend_reinvest: [0, 1],
  options_reinvest: [0, 1], inflation: [-0.95, 1],
};

export function restoreProjectionScenario(raw: unknown): ProjectionScenario {
  const result = { ...projectionDefaults };
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return result;
  const saved = raw as Record<string, unknown>;
  if (typeof saved.years === "number" && [5, 10, 15, 20, 30].includes(saved.years)) result.years = saved.years;
  for (const key of Object.keys(limits) as Array<keyof typeof limits>) {
    const value = saved[key];
    const [min, max] = limits[key];
    if (typeof value === "number" && Number.isFinite(value) && value >= min && value <= max) result[key] = value;
  }
  if (!Object.hasOwn(saved, "new_purchase_yield") && result.invested > 0) {
    const legacyYield = result.dividend_income / result.invested;
    if (Number.isFinite(legacyYield) && legacyYield <= limits.new_purchase_yield[1]) result.new_purchase_yield = legacyYield;
  }
  return result;
}

export function validProjectionDraft(raw: string): boolean {
  return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(raw.trim())
    && Number.isFinite(Number(raw));
}

export function accountScopedUrl(href: string, accountIds: string[]): string {
  const url = new URL(href);
  if (accountIds.length) url.searchParams.set("account_id", accountIds.join(","));
  else url.searchParams.delete("account_id");
  return `${url.pathname}${url.search}${url.hash}`;
}
