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

test("manual scenarios remain separate from explicit historical fetch and application", () => {
  const view = read("components/ProjectionView.tsx");
  assert.match(view, /loadReference\(true,/);
  assert.match(view, /Apply historical assumptions/);
  assert.match(view, /economics-projection-v1/);
  assert.match(view, /Manual|manually/);
  assert.match(view, /dividend_income: historicalIncome/);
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
    annual: status === "loaded" ? { 2025: n + 1 } : {}, growth: {}, error: null,
  });
  const ref = (holdings, next) => ({
    as_of: "2026-01-01T00:00:00Z", history_year: 2026, history_loaded: true, holdings, history: {}, history_next_offset: next,
  });
  const first = ref(Array.from({ length: 33 }, (_, n) => row(n, n < 30 ? "loaded" : "pending")), 30);
  const second = ref(Array.from({ length: 33 }, (_, n) => row(n, n < 30 ? "pending" : "loaded")), null);
  const merged = mergeHistoryBatch(first, second);
  assert.equal(merged.holdings.filter((h) => h.history_status === "loaded").length, 33);
  assert.equal(merged.holdings[0].annual[2025], 1);
  assert.equal(merged.holdings[32].annual[2025], 33);
  assert.throws(() => mergeHistoryBatch(first, { ...second, holdings: second.holdings.slice(1) }), /Holdings changed/);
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
  const input = (tree) => nodes(nodes(tree).find((n) => n.type === "label" && text(n).includes("Initial annual gross dividends"))).find((n) => n.type === "input");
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
  assert.equal(calculate(tree).props.disabled, false);
});
