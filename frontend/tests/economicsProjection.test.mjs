import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import ts from "typescript";

const read = (file) => readFileSync(new URL(`../src/${file}`, import.meta.url), "utf8");
const require = createRequire(import.meta.url);
function compile(file, load = require) {
  const code = ts.transpileModule(read(file), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = { exports: {} };
  new Function("require", "module", "exports", code)(load, mod, mod.exports);
  return mod.exports;
}
const settings = compile("lib/projectionSettings.ts");
const { mergeHistoryBatch } = compile("lib/projectionHistory.ts");

test("projection navigation preserves account scope without year or month filters", () => {
  const tabs = read("components/EconomicsTabs.tsx");
  assert.match(tabs, /href: "\/economics\/projection", label: "Projection", keys: \["account_id"\]/);
  assert.match(read("app/economics/projection/page.tsx"), /ProjectionView/);
});

test("historical loader fetches every batch and persists field provenance", () => {
  const view = read("components/ProjectionView.tsx");
  const settingsSource = read("lib/projectionSettings.ts");
  assert.match(view, /while \(offset != null\)/);
  assert.match(view, /Load historical scenario/);
  assert.match(view, /seedHistoricalScenario/);
  assert.match(settingsSource, /economics-projection-v2/);
  assert.match(view, /field provenance/i);
  assert.match(view, /scenario-summary/);
  assert.match(view, /accountScopeKey/);
  assert.match(view, /Calculate projection/);
  assert.match(view, /Net dividends reinvested/);
  assert.match(view, /Net options reinvested/);
});

test("saved scenarios are validated, strip unknown keys, and migrate a valid legacy yield", () => {
  const restored = settings.restoreProjectionScenario({
    invested: 1000, dividend_income: 40, years: 7, options_income: "100", tax_drag: null,
    dividend_growth: Infinity, unexpected: 123,
  });
  assert.equal(restored.years, 10);
  assert.equal(restored.options_income, 0);
  assert.equal(restored.tax_drag, 0);
  assert.equal(restored.dividend_growth, 0);
  assert.equal(restored.new_purchase_yield, .04);
  assert.equal("unexpected" in restored, false);
  assert.equal(settings.restoreProjectionScenario({ invested: 1000, dividend_income: 40, new_purchase_yield: .07 }).new_purchase_yield, .07);
  assert.equal(settings.restoreProjectionScenario(null).new_purchase_yield, 0);
  assert.equal(settings.restoreProjectionScenario({ new_purchase_yield: "bad" }).new_purchase_yield, 0);
});

test("account scope is preserved in the URL and removed for all accounts", () => {
  const selected = settings.accountScopedUrl("https://example.test/economics/projection?year=2025", ["a", "b"]);
  const parsed = new URL(selected, "https://example.test");
  assert.equal(parsed.searchParams.get("account_id"), "a,b");
  assert.equal(new URL(settings.accountScopedUrl(parsed.href, []), parsed).searchParams.has("account_id"), false);
});

test("history batches preserve prior results and reject changed holdings", () => {
  const row = (n, status) => ({
    security_id: `S${n}`, provider_symbol: `T${n}`, history_status: status,
    quantity: 1, annual: status === "loaded" ? { 2025: n + 1 } : {},
    annual_close: status === "loaded" ? { 2025: n + 10 } : {}, growth: {}, error: null,
  });
  const ref = (holdings, next) => ({
    as_of: "2026-01-01T00:00:00Z", history_year: 2026, history_loaded: true, holdings, history: {}, history_next_offset: next,
  });
  const first = ref(Array.from({ length: 33 }, (_, n) => row(n, n < 30 ? "loaded" : "pending")), 30);
  const second = ref(Array.from({ length: 33 }, (_, n) => row(n, n < 30 ? "pending" : "loaded")), null);
  const merged = mergeHistoryBatch(first, second);
  assert.equal(merged.holdings.filter((h) => h.history_status === "loaded").length, 33);
  assert.equal(merged.holdings[0].annual[2025], 1);
  assert.equal(merged.holdings[0].annual_close[2025], 10);
  assert.equal(merged.holdings[32].annual[2025], 33);
  assert.throws(() => mergeHistoryBatch(first, { ...second, holdings: second.holdings.slice(1) }), /Holdings changed/);
});

test("historical seeding keeps external contributions manual and rejects partial history", () => {
  const metric = (cagr) => ({
    cagr, start_year: 2022, end_year: 2025, covered_symbols: 1, total_symbols: 1,
    covered_shares: 10, total_shares: 10, covered_income_eur: 50,
    covered_start_value_eur: 500, covered_end_value_eur: 600,
  });
  const reference = {
    as_of: "2026-01-01T00:00:00Z", history_year: 2026, history_loaded: true,
    history: {}, history_next_offset: null,
    holdings: [{ security_id: "S1", quantity: 10, value_eur: 1000, annual: {}, annual_close: {} }],
  };
  const summary = {
    history: { "3": metric(.1), "5": metric(.1), "10": metric(.1) },
    price_history: { "3": metric(.05), "5": metric(.05), "10": metric(.05) },
    options: {
      start_year: 2023, end_year: 2025, annual_income_eur: { 2023: 0, 2024: 300, 2025: 600 },
      observed_start_year: 2020, observed_end_year: 2025, covered: true,
      average_income_eur: 300, growth: null, no_option_flows: false, negative_average: false,
      unlinked_movements: 0, undated_movements: 0, invalid_amount_movements: 0,
    },
    dividend_deductions: { start_year: 2023, end_year: 2025, available: true, rate: .2 },
    ledger: { observed_start_year: 2020, observed_end_year: 2025, movement_count: 20, undated_movement_count: 0, account_ids: [] },
  };
  const seeded = settings.seedHistoricalScenario(settings.projectionDefaults, reference, summary, 3);
  assert.equal(seeded.scenario.invested, 1000);
  assert.equal(seeded.scenario.dividend_income, 50);
  assert.equal(seeded.scenario.options_income, 300);
  assert.equal(seeded.scenario.monthly_contribution, 0);
  assert.equal(seeded.provenance.monthly_contribution.status, "missing");
  assert.equal(seeded.provenance.invested.status, "current");
  assert.equal(seeded.provenance.cash.status, "assumed");
  assert.ok(settings.requiredProjectionFields(seeded.scenario, seeded.provenance, true).includes("monthly_contribution"));

  const partial = { ...summary, history: { ...summary.history, "3": { ...metric(.1), covered_symbols: 0, covered_shares: 0 } } };
  const partialSeed = settings.seedHistoricalScenario(settings.projectionDefaults, reference, partial, 3);
  assert.equal(partialSeed.scenario.dividend_income, 0);
  assert.equal(partialSeed.provenance.dividend_income.status, "missing");
  assert.ok(settings.requiredProjectionFields(partialSeed.scenario, partialSeed.provenance, true).includes("dividend_income"));

  const emptyReference = { ...reference, holdings: [] };
  const noOptionSummary = {
    ...summary,
    options: { ...summary.options, no_option_flows: true, covered: false, average_income_eur: 0 },
  };
  const emptySeed = settings.seedHistoricalScenario(settings.projectionDefaults, emptyReference, noOptionSummary, 3);
  assert.equal(emptySeed.provenance.appreciation.status, "assumed");
  assert.equal(emptySeed.provenance.new_purchase_yield.status, "assumed");
  const zeroScenario = { ...emptySeed.scenario };
  const zeroProvenance = {
    ...emptySeed.provenance,
    monthly_contribution: { status: "manual", detail: "Confirmed 0" },
  };
  const zeroRequired = settings.requiredProjectionFields(zeroScenario, zeroProvenance, false);
  assert.equal(zeroRequired.includes("appreciation"), false);
  assert.equal(zeroRequired.includes("new_purchase_yield"), false);
  assert.equal(zeroRequired.includes("dividend_income"), false);

  const contributionScenario = { ...zeroScenario, monthly_contribution: 100 };
  const contributionRequired = settings.requiredProjectionFields(contributionScenario, zeroProvenance, false);
  assert.ok(contributionRequired.includes("appreciation"));
  assert.ok(contributionRequired.includes("new_purchase_yield"));
  assert.equal(contributionRequired.includes("dividend_income"), false);
  const fundedScenario = { ...zeroScenario, invested: 1000 };
  const fundedRequired = settings.requiredProjectionFields(fundedScenario, zeroProvenance, false);
  assert.ok(fundedRequired.includes("dividend_income"));
  assert.ok(fundedRequired.includes("appreciation"));
});

test("manual zero resolves required inputs; account changes invalidate automatic provenance", () => {
  const provenance = settings.initialProjectionProvenance();
  const manual = settings.markProjectionFieldManual(provenance, "monthly_contribution");
  assert.equal(manual.monthly_contribution.status, "manual");
  const restored = settings.restoreProjectionState({
    version: 2, scenario: { invested: 1000, monthly_contribution: 0 }, provenance: {
      invested: { status: "current", detail: "Cached value" },
      monthly_contribution: { status: "manual", detail: "Manual zero" },
    }, scopeKey: "account-a",
  }, "account-b");
  assert.equal(restored.provenance.invested.status, "missing");
  assert.equal(restored.provenance.monthly_contribution.status, "manual");
  assert.equal(settings.isCurrentProjectionRequest(4, 5, "account-a", "account-b"), false);
  assert.equal(settings.isCurrentProjectionRequest(4, 4, "account-a", "account-a"), true);
});

test("restored provenance cannot validate missing or invalid saved scenario fields", () => {
  const invalidAuto = settings.restoreProjectionState({
    version: 2,
    scenario: { invested: "1000", monthly_contribution: 0 },
    provenance: {
      invested: { status: "auto", detail: "Previously loaded" },
      monthly_contribution: { status: "manual", detail: "Confirmed 0" },
    },
    scopeKey: "",
  }, "");
  assert.equal(invalidAuto.scenario.invested, 0);
  assert.equal(invalidAuto.provenance.invested.status, "missing");
  assert.ok(settings.requiredProjectionFields(invalidAuto.scenario, invalidAuto.provenance, false).includes("invested"));

  const absentManual = settings.restoreProjectionState({
    version: 2,
    scenario: { monthly_contribution: 0 },
    provenance: {
      invested: { status: "manual", detail: "Stale confirmation" },
      monthly_contribution: { status: "manual", detail: "Confirmed 0" },
    },
    scopeKey: "",
  }, "");
  assert.equal(absentManual.provenance.invested.status, "missing");
  assert.ok(settings.requiredProjectionFields(absentManual.scenario, absentManual.provenance, false).includes("invested"));
});

test("reference refresh invalidates forecasts and history controls lock while busy", () => {
  const view = read("components/ProjectionView.tsx");
  assert.match(view, /forecastId\.current\+\+;\s*setRows\(\[\]\);\s*setForecastError\(""\);\s*setProvenance/);
  assert.match(view, /Historical scenario lookback<\/span><select className=\{inputClass\} disabled=\{busy\}/);
  assert.match(view, /Projection horizon<\/span><select className=\{inputClass\} disabled=\{busy\}/);
});

test("history summary proxy forwards batches and validation failures", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options });
    return Response.json({ detail: "invalid" }, { status: 422 });
  };
  try {
    const route = compile("app/api/economics/projection/[kind]/route.ts", (name) => {
      if (name === "@/lib/api") return { API_BASE_URL: "http://projection-backend" };
      if (name === "next/server") return { NextResponse: Response };
      return require(name);
    });

    const body = JSON.stringify({ year: 2026, holdings: [] });
    const response = await route.POST(new Request("http://frontend/api/economics/projection/history-summary", {
      method: "POST", body,
    }), { params: Promise.resolve({ kind: "history-summary" }) });
    assert.equal(response.status, 422);
    assert.equal(calls[0].url, "http://projection-backend/api/economics/projection/history-summary");
    assert.equal(calls[0].options.body, body);
  } finally { globalThis.fetch = originalFetch; }
});

test("scenario-summary proxy forwards ledger scope and preserves errors", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options });
    return Response.json({ error: "stale scope" }, { status: 409 });
  };
  try {
    const route = compile("app/api/economics/projection/[kind]/route.ts", (name) => {
      if (name === "@/lib/api") return { API_BASE_URL: "http://projection-backend" };
      if (name === "next/server") return { NextResponse: Response };
      return require(name);
    });
    const body = JSON.stringify({ year: 2026, lookback: 3, account_ids: ["a"], holdings: [] });
    const response = await route.POST(new Request("http://frontend/api/economics/projection/scenario-summary", {
      method: "POST", body,
    }), { params: Promise.resolve({ kind: "scenario-summary" }) });
    assert.equal(response.status, 409);
    assert.equal(calls[0].url, "http://projection-backend/api/economics/projection/scenario-summary");
    assert.equal(calls[0].options.body, body);
  } finally { globalThis.fetch = originalFetch; }
});

test("invalid draft remains visible and blocks calculation after blur", () => {
  let cursor = 0;
  const slots = [];
  const hooks = {
    useState(initial) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
      return [slots[i], (next) => { slots[i] = typeof next === "function" ? next(slots[i]) : next; }];
    },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial }; },
    useEffect() { cursor++; },
    useCallback(fn) { cursor++; return fn; },
  };
  const component = compile("components/ProjectionView.tsx", (name) => {
    if (name === "react") return hooks;
    if (name === "@/lib/projectionSettings") return settings;
    if (name === "@/lib/projectionHistory") return { mergeHistoryBatch };
    if (name === "@/lib/portfolio-api") return { listAccounts() {} };
    if (name === "@/lib/accountDisplay") return { getAccountName() {} };
    if (name === "recharts") return {};
    if (name.startsWith("@/components/")) return { default: () => null };
    return require(name);
  }).default;
  const render = () => { cursor = 0; return component(); };
  const nodes = (node) => !node ? [] : Array.isArray(node) ? node.flatMap(nodes) :
    React.isValidElement(node) ? [node, ...nodes(node.props.children)] : [];
  const text = (node) => Array.isArray(node) ? node.map(text).join("") :
    React.isValidElement(node) ? text(node.props.children) : String(node ?? "");
  const input = (tree, label = "Initial annual gross dividends") => nodes(nodes(tree).find((n) => n.type === "label" && text(n).includes(label))).find((n) => n.type === "input");
  const calculate = (tree) => nodes(tree).find((n) => n.type === "button" && text(n) === "Calculate projection");
  let tree = render();
  input(tree).props.onChange({ target: { value: "42" } });
  tree = render();
  input(tree).props.onChange({ target: { value: "" } });
  tree = render();
  assert.equal(calculate(tree).props.disabled, true);
  assert.equal(input(tree).props["aria-invalid"], true);
  input(tree).props.onBlur();
  tree = render();
  assert.equal(input(tree).props.value, "");
  assert.equal(calculate(tree).props.disabled, true);
  input(tree).props.onChange({ target: { value: "42.5" } });
  tree = render();
  assert.equal(calculate(tree).props.disabled, true);
  for (const label of [
    "Initial invested portfolio", "Monthly external contribution", "Annual capital appreciation",
    "Annual organic dividend growth", "Effective dividend deductions",
  ]) {
    input(tree, label).props.onChange({ target: { value: "0" } });
  }
  tree = render();
  assert.equal(calculate(tree).props.disabled, false);
});
