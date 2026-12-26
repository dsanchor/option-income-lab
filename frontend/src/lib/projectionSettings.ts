import type {
  ProjectionField,
  ProjectionFieldProvenance,
  ProjectionProvenance,
  ProjectionProvenanceStatus,
  ProjectionReference,
  ProjectionScenario,
  ProjectionScenarioSummary,
} from "@/types/projection";

export const projectionDefaults: ProjectionScenario = {
  years: 10, invested: 0, cash: 0, monthly_contribution: 0, contribution_growth: 0,
  appreciation: 0, dividend_income: 0, new_purchase_yield: 0, dividend_growth: 0,
  tax_drag: 0, options_income: 0, options_growth: 0, dividend_reinvest: 0,
  options_reinvest: 0, inflation: 0,
};
export const projectionStorageKey = "economics-projection-v2";
export const legacyProjectionStorageKey = "economics-projection-v1";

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

function validSavedValue(key: ProjectionField, value: unknown): value is number {
  const [min, max] = limits[key];
  return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max;
}

export function accountScopedUrl(href: string, accountIds: string[]): string {
  const url = new URL(href);
  if (accountIds.length) url.searchParams.set("account_id", accountIds.join(","));
  else url.searchParams.delete("account_id");
  return `${url.pathname}${url.search}${url.hash}`;
}

const fieldKeys = Object.keys(limits) as ProjectionField[];
const zeroAssumptions: ProjectionField[] = [
  "cash", "contribution_growth", "options_growth", "dividend_reinvest",
  "options_reinvest", "inflation", "new_purchase_yield",
];
const allowedProvenance = new Set<ProjectionProvenanceStatus>([
  "auto", "current", "manual", "assumed", "missing",
]);

export function accountScopeKey(accountIds: string[]): string {
  return [...accountIds].sort().join(",");
}

export function initialProjectionProvenance(): ProjectionProvenance {
  const provenance = {} as ProjectionProvenance;
  for (const key of fieldKeys) {
    const essential = ["invested", "monthly_contribution", "appreciation", "dividend_income"].includes(key);
    provenance[key] = essential
      ? { status: "missing", detail: "Load a historical scenario or enter a value, including 0 if appropriate." }
      : { status: "assumed", detail: "Assumed 0; editable." };
  }
  return provenance;
}

export function restoreProjectionState(raw: unknown, scopeKey: string): {
  scenario: ProjectionScenario;
  provenance: ProjectionProvenance;
  legacyNeedsConfirmation: boolean;
} {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { scenario: { ...projectionDefaults }, provenance: initialProjectionProvenance(), legacyNeedsConfirmation: false };
  }
  const saved = raw as Record<string, unknown>;
  if (saved.version !== 2) {
    return {
      scenario: restoreProjectionScenario(raw),
      provenance: Object.fromEntries(fieldKeys.map((key) => [
        key, { status: "missing", detail: "Saved before provenance tracking; confirm these saved values or load a new scenario." },
      ])) as ProjectionProvenance,
      legacyNeedsConfirmation: true,
    };
  }
  const scenario = restoreProjectionScenario(saved.scenario);
  const rawProvenance = saved.provenance && typeof saved.provenance === "object"
    ? saved.provenance as Record<string, unknown>
    : {};
  const rawScenario = saved.scenario && typeof saved.scenario === "object"
    ? saved.scenario as Record<string, unknown>
    : {};
  const provenance = initialProjectionProvenance();
  for (const key of fieldKeys) {
    const value = rawProvenance[key];
    if (!value || typeof value !== "object") continue;
    const item = value as Record<string, unknown>;
    if (typeof item.status !== "string" || !allowedProvenance.has(item.status as ProjectionProvenanceStatus)) continue;
    provenance[key] = {
      status: item.status as ProjectionProvenanceStatus,
      detail: typeof item.detail === "string" ? item.detail : "",
      scopeDependent: item.scopeDependent === true,
    };
  }
  for (const key of fieldKeys) {
    if (!validSavedValue(key, rawScenario[key])) {
      provenance[key] = {
        status: "missing",
        detail: "Saved value is missing or invalid; enter and confirm this assumption.",
      };
    }
  }
  const storedScopeKey = typeof saved.scopeKey === "string" ? saved.scopeKey : "";
  const scopedProvenance = storedScopeKey === scopeKey ? provenance : invalidateAutoProvenance(provenance);
  return {
    scenario,
    provenance: scopedProvenance,
    legacyNeedsConfirmation: saved.legacyNeedsConfirmation === true,
  };
}

export function invalidateAutoProvenance(provenance: ProjectionProvenance): ProjectionProvenance {
  return Object.fromEntries(fieldKeys.map((key) => {
    const field = provenance[key];
    return [key, field.status === "auto" || field.status === "current" || field.scopeDependent
      ? { status: "missing", detail: "Account scope changed; load a new historical scenario or enter this value." }
      : field];
  })) as ProjectionProvenance;
}

export function confirmSavedProvenance(): ProjectionProvenance {
  return Object.fromEntries(fieldKeys.map((key) => [
    key, { status: "manual", detail: "Saved value explicitly confirmed by you." },
  ])) as ProjectionProvenance;
}

export function markProjectionFieldManual(
  provenance: ProjectionProvenance,
  field: ProjectionField,
): ProjectionProvenance {
  return {
    ...provenance,
    [field]: { status: "manual", detail: "Entered or confirmed by you." },
  };
}

export function isCurrentProjectionRequest(
  requestId: number,
  currentRequestId: number,
  expectedScope: string,
  currentScope: string,
): boolean {
  return requestId === currentRequestId && expectedScope === currentScope;
}

function field(
  status: ProjectionProvenanceStatus,
  detail: string,
  scopeDependent = false,
): ProjectionFieldProvenance {
  return { status, detail, scopeDependent };
}

function coverageIsComplete(
  summary: { covered_symbols: number; total_symbols: number; covered_shares: number; total_shares: number },
  holdingCount: number,
): boolean {
  return summary.total_symbols === holdingCount
    && summary.covered_symbols === summary.total_symbols
    && Math.abs(summary.covered_shares - summary.total_shares) <= Math.max(1e-8, summary.total_shares * 1e-8);
}

export function seedHistoricalScenario(
  current: ProjectionScenario,
  reference: ProjectionReference,
  summary: ProjectionScenarioSummary,
  lookback: 3 | 5 | 10,
): { scenario: ProjectionScenario; provenance: ProjectionProvenance } {
  const scenario = { ...projectionDefaults, years: current.years };
  const provenance: ProjectionProvenance = Object.fromEntries(
    fieldKeys.map((key) => [key, field("assumed", "Assumed 0; editable.")]),
  ) as ProjectionProvenance;
  provenance.monthly_contribution = field(
    "missing",
    "No external cash-deposit history exists; enter your planned monthly contribution, including 0 if appropriate.",
  );
  const holdings = reference.holdings;
  const hasHoldings = holdings.length > 0;
  const allPriced = hasHoldings && holdings.every((holding) => holding.value_eur != null && Number.isFinite(holding.value_eur));
  const currentValue = holdings.reduce((total, holding) => total + (holding.value_eur ?? 0), 0);
  if (!hasHoldings || allPriced) {
    scenario.invested = currentValue;
    provenance.invested = field("current", hasHoldings ? `Current cached market value as of ${reference.as_of}.` : "No positive holdings in this account scope.");
  } else {
    provenance.invested = field("missing", "Current market value is partial because one or more holdings lack a valid price.");
  }

  const dividends = summary.history[String(lookback)];
  const fullDividendCoverage = !hasHoldings || coverageIsComplete(dividends, holdings.length);
  const income = hasHoldings && fullDividendCoverage ? (dividends?.covered_income_eur ?? 0) : 0;
  if (!hasHoldings || fullDividendCoverage) {
    scenario.dividend_income = income;
    provenance.dividend_income = field(hasHoldings ? "auto" : "assumed", hasHoldings
      ? `Current shares × last complete-year Yahoo dividends; full coverage ${dividends?.end_year}.`
      : "No positive holdings; assumed no current dividend income.");
    if (income > 0 && dividends?.cagr != null && Number.isFinite(dividends.cagr)
        && dividends.cagr >= -1 && dividends.cagr <= 10) {
      scenario.dividend_growth = dividends.cagr;
      provenance.dividend_growth = field("auto", `Fixed-current-holdings organic dividend CAGR, ${dividends.start_year}–${dividends.end_year}.`);
    } else if (income > 0) {
      provenance.dividend_growth = field("missing", "Dividend growth is not reliably computable for this lookback; enter a rate.");
    } else {
      provenance.dividend_growth = field("assumed", "No positive starting dividend income; growth set to 0.");
    }
  } else {
    provenance.dividend_income = field("missing", "Yahoo dividend or FX coverage is partial; enter full-portfolio annual gross income.");
    provenance.dividend_growth = field("missing", "Yahoo dividend or FX coverage is partial; enter full-portfolio organic growth.");
  }

  const priceHistory = summary.price_history[String(lookback)];
  const fullPriceCoverage = !hasHoldings || coverageIsComplete(priceHistory, holdings.length);
  if (!hasHoldings) {
    scenario.appreciation = 0;
    provenance.appreciation = field("assumed", "No positive holdings; assumed 0 because no historical price proxy is available.");
  } else if (fullPriceCoverage && priceHistory.cagr != null && Number.isFinite(priceHistory.cagr)
      && priceHistory.cagr >= -1 && priceHistory.cagr <= 1) {
    scenario.appreciation = priceHistory.cagr;
    provenance.appreciation = field("auto", `Split-adjusted Yahoo Close price CAGR, ${priceHistory.start_year}–${priceHistory.end_year}; dividends and FX changes excluded.`);
  } else {
    provenance.appreciation = field("missing", "Historical price or currency coverage is partial, or its rate is outside supported bounds.");
  }

  const deductions = summary.dividend_deductions;
  if (income > 0 && deductions.available && deductions.rate != null) {
    scenario.tax_drag = deductions.rate;
    provenance.tax_drag = field("auto", `Observed cash-dividend gross less net (withholding + fees as recorded), ${deductions.start_year}–${deductions.end_year}.`);
  } else if (income > 0) {
    provenance.tax_drag = field("missing", "Complete cash-dividend deductions were unavailable; enter the effective fees + withholding rate.");
  } else {
    provenance.tax_drag = field("assumed", "No positive starting dividend income; deductions set to 0.");
  }

  if (!hasHoldings) {
    scenario.new_purchase_yield = 0;
    provenance.new_purchase_yield = field("assumed", "No positive holdings to form a yield proxy; assumed 0 until future purchases are planned.");
  } else if (allPriced && fullDividendCoverage && currentValue > 0) {
    const yieldProxy = currentValue > 0 ? income / currentValue : 0;
    if (Number.isFinite(yieldProxy) && yieldProxy >= 0 && yieldProxy <= 10) {
      scenario.new_purchase_yield = yieldProxy;
      provenance.new_purchase_yield = field("auto", "Proxy: current holdings’ last complete-year gross income ÷ current market value.");
    } else {
      provenance.new_purchase_yield = field("missing", "Current portfolio yield proxy is outside supported bounds.");
    }
  } else {
    provenance.new_purchase_yield = field("missing", "Current portfolio yield proxy lacks full price and dividend coverage.");
  }

  const options = summary.options;
  if (options.no_option_flows) {
    provenance.options_income = field("assumed", `No option cash flows recorded; using €0. Observed ledger years: ${summary.ledger.observed_start_year ?? "unknown"}–${summary.ledger.observed_end_year ?? "unknown"}.`, true);
  } else if (options.covered && options.average_income_eur != null && options.average_income_eur >= 0) {
    scenario.options_income = options.average_income_eur;
    provenance.options_income = field("auto", `Mean net linked option cash flows, ${options.start_year}–${options.end_year}; zero-flow years included.`);
  } else if (options.negative_average) {
    provenance.options_income = field("missing", `Historical mean is negative and cannot be modeled as annual income; evidence retained for ${options.start_year}–${options.end_year}. Enter a future nonnegative baseline.`);
  } else {
    provenance.options_income = field("missing", `Option history is incomplete or has unlinked, undated, or invalid-value movements; observed ledger years ${options.observed_start_year ?? "unknown"}–${options.observed_end_year ?? "unknown"}.`);
  }
  if (options.growth != null && Number.isFinite(options.growth)) {
    scenario.options_growth = options.growth;
    provenance.options_growth = field("auto", `CAGR of positive annual net option flows, ${options.start_year}–${options.end_year}.`);
  } else {
    provenance.options_growth = field("assumed", "No reliable positive-flow CAGR; assumed 0.");
  }

  for (const key of zeroAssumptions) {
    if (key === "new_purchase_yield" || key === "options_growth") continue;
    scenario[key] = 0;
    provenance[key] = field("assumed", "Assumed 0; editable.");
  }
  return { scenario, provenance };
}

export function requiredProjectionFields(
  scenario: ProjectionScenario,
  provenance: ProjectionProvenance,
  hasHoldings: boolean,
): ProjectionField[] {
  const required: ProjectionField[] = ["invested", "monthly_contribution"];
  const futurePurchases = scenario.monthly_contribution > 0
    || scenario.dividend_reinvest > 0 && scenario.dividend_income > 0
    || scenario.options_reinvest > 0 && scenario.options_income > 0;
  if (hasHoldings || scenario.invested > 0 || futurePurchases) required.push("appreciation");
  if (hasHoldings || scenario.invested > 0) required.push("dividend_income");
  if (scenario.dividend_income > 0) required.push("dividend_growth", "tax_drag");
  if (provenance.options_income.status === "missing") required.push("options_income");
  if (futurePurchases) required.push("new_purchase_yield");
  return required.filter((key) => {
    const status = provenance[key].status;
    return status !== "auto" && status !== "current" && status !== "manual";
  });
}
