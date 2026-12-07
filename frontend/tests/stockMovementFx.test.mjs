import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(new URL("../package.json", import.meta.url));
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function compile(path, load = require, fetch = globalThis.fetch, extra = "") {
  const source = readFileSync(new URL(`../src/${path}`, import.meta.url), "utf8");
  const code = ts.transpileModule(source + extra, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = { exports: {} };
  new Function("require", "module", "exports", "fetch", code)(load, mod, mod.exports, fetch);
  return mod.exports;
}

const cashFx = compile("lib/cashDividendFx.ts");
const fx = compile("lib/stockMovementFx.ts", (id) => id === "@/lib/cashDividendFx" ? cashFx : require(id));
const base = (patch = {}) => ({
  currency: "USD", trade_date: "2026-11-30", trade_value: "812.70", fees: "", fx_rate: "0.917936479",
  ...patch,
});

function hooks() {
  let cursor = 0;
  const slots = [];
  const pending = [];
  const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  return {
    react: {
      ...React,
      useState(initial) {
        const i = cursor++;
        slots[i] ??= { value: typeof initial === "function" ? initial() : initial };
        return [slots[i].value, (value) => {
          slots[i].value = typeof value === "function" ? value(slots[i].value) : value;
        }];
      },
      useRef(initial) { return slots[cursor++] ??= { current: initial }; },
      useMemo(fn) { cursor++; return fn(); },
      useCallback(fn, deps) {
        const i = cursor++;
        if (!same(slots[i]?.deps, deps)) slots[i] = { value: fn, deps };
        return slots[i].value;
      },
      useEffect(fn, deps) {
        const i = cursor++;
        if (!same(slots[i]?.deps, deps)) {
          slots[i]?.cleanup?.();
          slots[i] = { deps };
          pending.push(() => { slots[i].cleanup = fn(); });
        }
      },
    },
    render(fn, props) { cursor = 0; return fn(props); },
    flush() { pending.splice(0).forEach((fn) => fn()); },
    unmount() { slots.forEach((s) => s.cleanup?.()); },
  };
}

function dialogModule(h, api) {
  return compile("components/AddMovementDialog.tsx", (id) => {
    if (id === "react") return h.react;
    if (id === "@/lib/cashDividendFx") return cashFx;
    if (id === "@/lib/stockMovementFx") return fx;
    if (id === "@/lib/portfolio-api") return api;
    if (id === "@/types/portfolio") return compile("types/portfolio.ts");
    if (id === "@/lib/accountDisplay") return { formatAccountName: () => "Fidelity NetBenefits" };
    if (id.startsWith("@/components/")) return { default: () => null };
    return require(id);
  }, undefined, "\nexport { BuyForm, SellForm, OptionForm, FxHelper, StockEurSummary };\n");
}

function nodes(tree) {
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  if (!tree || typeof tree !== "object") return [];
  return [tree, ...nodes(tree.props?.children)];
}

function text(tree) {
  if (Array.isArray(tree)) return tree.map(text).join("");
  if (tree === null || tree === undefined || typeof tree === "boolean") return "";
  return typeof tree === "object" ? text(tree.props?.children) : String(tree);
}

function field(tree, label) {
  const group = nodes(tree).find((n) => n.type === "div" &&
    React.Children.toArray(n.props.children).some((c) => c.type === "label" && text(c) === label));
  return nodes(group).find((n) => n.type === "input");
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

test("screenshot amounts, fees, rate edits, EUR identity and other currencies use exact conversions", () => {
  const money = fx.stockMovementMoney(base());
  assert.equal(money.gross.eur_amount, "746.006976");
  assert.equal(money.fees.total_eur, "0.000000");
  assert.deepEqual(money.fx, { rate: "0.917936479", rate_source: "ECB" });
  let state = fx.updateStockMovementFx(base(), { trade_value: "100", fees: "2.50" });
  assert.equal(fx.stockMovementMoney(state).gross.eur_amount, "91.793648");
  assert.equal(fx.stockMovementMoney(state).fees.total_eur, "2.294841");
  state = fx.updateStockMovementFx(state, { fx_rate: "0.8" });
  assert.equal(fx.stockMovementMoney(state).fees.total_eur, "2.000000");
  for (const currency of ["GBP", "CHF"]) {
    assert.equal(fx.stockMovementMoney(base({ currency, fx_rate: "1.1", fees: "0" })).gross.eur_amount, "893.970000");
  }
  const eur = fx.stockMovementMoney(base({ currency: "EUR", fx_rate: "", fees: "2.50" }));
  assert.equal(eur.gross.eur_amount, "812.70");
  assert.equal(eur.fees.total_eur, "2.50");
  assert.equal(eur.fx.rate, "1");
  assert.equal(fx.stockMovementMoney(base({ trade_value: "1.000001", fx_rate: "0.5" })).gross.eur_amount, "0.500001");
});

test("currency/date changes invalidate FX; missing or invalid rates cannot silently save zero EUR", () => {
  for (const patch of [{ currency: "GBP" }, { trade_date: "2026-12-01" }]) {
    const state = fx.updateStockMovementFx(base(), patch);
    assert.equal(state.fx_rate, "");
    assert.throws(() => fx.stockMovementMoney(state), /valid trade-date FX/);
    assert.equal(fx.updateStockMovementFx(state, { fx_rate: "0.8" }, base()), state);
  }
  for (const rate of ["", "0", "-1", "NaN", "Infinity"]) {
    assert.throws(() => fx.stockMovementMoney(base({ fx_rate: rate })), /valid trade-date FX/);
  }
});

for (const txnType of ["BUY", "SELL"]) test(`real ${txnType} handlers update previews and serialize fetched FX; stale context cannot save`, async () => {
  const h = hooks();
  const requests = [];
  const api = compile("lib/portfolio-api.ts", require, async (url, init) => {
    if (url === "/api/securities") return { ok: true, json: async () => ({ securities: [] }) };
    if (url === "/api/portfolio/accounts") return { ok: true, json: async () => ({ accounts: [] }) };
    requests.push(JSON.parse(init.body));
    return { ok: true, json: async () => ({ id: "saved" }) };
  });
  const mod = dialogModule(h, api);
  const originalDocument = globalThis.document;
  globalThis.document = { addEventListener() {}, removeEventListener() {} };
  try {
    const props = { onClose() {}, onCreated() {} };
    const render = () => h.render(mod.default, props);
    render();
    h.flush();
    await tick();
    let tree = render();
    if (txnType === "SELL") {
      nodes(tree).find((n) => n.type === "button" && text(n).startsWith("Sell")).props.onClick();
      tree = render();
    }
    const StockForm = txnType === "BUY" ? mod.BuyForm : mod.SellForm;
    let stock = nodes(tree).find((n) => n.type === StockForm);
    stock.props.onChange({ ...base({ fx_rate: "" }), security_id: "XNAS:MSFT", quantity: "1.6490", account_id: "fidelity" });
    tree = render();
    stock = nodes(tree).find((n) => n.type === StockForm);
    await nodes(tree).find((n) => n.type === "form").props.onSubmit({ preventDefault() {} });
    assert.equal(requests.length, 0);
    const stockTree = StockForm(stock.props);
    const oldHelper = nodes(stockTree).find((n) => n.type === mod.FxHelper);
    oldHelper.props.onRate("0.917936479");
    tree = render();
    stock = nodes(tree).find((n) => n.type === StockForm);
    const preview = (form) => renderToStaticMarkup(React.createElement(mod.StockEurSummary, { form, txnType }));
    const summary = preview(stock.props.form);
    assert.match(summary, /746\.006976/);
    assert.match(summary, /452\.399622/);

    field(StockForm(stock.props), txnType === "BUY" ? "Trade value (net consideration) *" : "Trade value (gross proceeds) *")
      .props.onChange({ target: { value: "100" } });
    stock = nodes(render()).find((n) => n.type === StockForm);
    field(StockForm(stock.props), "Fees").props.onChange({ target: { value: "2.50" } });
    stock = nodes(render()).find((n) => n.type === StockForm);
    assert.match(preview(stock.props.form), txnType === "BUY" ? /94\.088489/ : /89\.498807/);
    nodes(StockForm(stock.props)).find((n) => n.type === mod.FxHelper).props.onRate("0.8");
    stock = nodes(render()).find((n) => n.type === StockForm);
    assert.match(preview(stock.props.form), txnType === "BUY" ? /EUR 82\.00/ : /EUR 78\.00/);
    stock.props.onChange({ trade_date: "2026-12-01" });
    oldHelper.props.onRate("0.9");
    stock = nodes(render()).find((n) => n.type === StockForm);
    assert.equal(stock.props.form.fx_rate, "");
    stock.props.onChange(base());
    stock = nodes(render()).find((n) => n.type === StockForm);
    nodes(StockForm(stock.props)).find((n) => n.type === mod.FxHelper).props.onRate("0.917936479");
    tree = render();
    await nodes(tree).find((n) => n.type === "form").props.onSubmit({ preventDefault() {} });
    assert.equal(requests[0].gross.eur_amount, "746.006976");
    assert.equal(requests[0].fees.total_eur, "0.000000");
    assert.equal(requests[0].fx.rate, "0.917936479");
    assert.equal(requests[0].account_id, "fidelity");
    assert.equal(requests[0].net, undefined);
  } finally {
    h.unmount();
    globalThis.document = originalDocument;
  }
});

for (const txnType of ["BUY", "SELL", "CALL_BUY", "CALL_SELL", "PUT_BUY", "PUT_SELL"]) {
  test(`${txnType} records identical requests and visibly retains returned duplicate warnings`, async () => {
    const h = hooks();
    const requests = [];
    const warning = {
      type: "PROBABLE_DUPLICATE",
      existing_movement_id: "mvt_first",
      message: "Possible duplicate of previously committed movement mvt_first",
    };
    const api = compile("lib/portfolio-api.ts", require, async (url, init) => {
      if (url === "/api/securities") return { ok: true, json: async () => ({ securities: [] }) };
      if (url === "/api/portfolio/accounts") return { ok: true, json: async () => ({ accounts: [] }) };
      requests.push(JSON.parse(init.body));
      const movement = { id: `mvt_${requests.length}`, warnings: requests.length === 2 ? [warning] : [] };
      return { ok: true, status: 201, json: async () => movement };
    });
    const mod = dialogModule(h, api);
    const originalDocument = globalThis.document;
    globalThis.document = { addEventListener() {}, removeEventListener() {} };
    try {
      let completed = 0;
      const props = { onClose() {}, onCreated() { completed++; } };
      const render = () => h.render(mod.default, props);
      render();
      h.flush();
      await tick();
      let tree = render();
      const label = { CALL_BUY: "Call Buy", CALL_SELL: "Call Sell", PUT_BUY: "Put Buy", PUT_SELL: "Put Sell" }[txnType] ??
        (txnType === "BUY" ? "Buy" : "Sell");
      nodes(tree).find((n) => n.type === "button" && text(n).startsWith(label)).props.onClick();
      tree = render();
      const Form = { BUY: mod.BuyForm, SELL: mod.SellForm }[txnType] ?? mod.OptionForm;
      nodes(tree).find((n) => n.type === Form).props.onChange({
        ...base({ currency: "EUR" }), security_id: "XNAS:MSFT", quantity: "1", account_id: "fidelity",
        gross_amount_usd: "100", gross_eur_amount: "90", commission_eur: "1",
      });

      for (let attempt = 1; attempt <= 3; attempt++) {
        await nodes(render()).find((n) => n.type === "form").props.onSubmit({ preventDefault() {} });
        tree = render();
        assert.match(text(tree), /Movement recorded/);
        const alerts = nodes(tree).filter((n) => n.props?.role === "alert");
        assert.equal(alerts.length, attempt === 2 ? 1 : 0);
        if (attempt === 2) {
          assert.match(text(alerts[0]), /Persistent warnings — saved with this movement/);
          assert.match(text(render()), /Possible duplicate of previously committed movement mvt_first/);
          assert.deepEqual(requests[0], requests[1]);
          assert.equal(nodes(tree).some((n) => n.type === "form"), false);
        }
        if (attempt < 3) {
          nodes(tree).find((n) => n.type === "button" && text(n) === "Add another").props.onClick();
          assert.doesNotMatch(text(render()), /Possible duplicate|Movement recorded/);
        }
      }
      nodes(tree).find((n) => n.type === "button" && text(n) === "Done").props.onClick();
      assert.equal(completed, 1);
      assert.equal(requests.length, 3);
    } finally {
      h.unmount();
      globalThis.document = originalDocument;
    }
  });
}

for (const [status, error] of [[400, "validation_error"], [409, "idempotency_conflict"], [503, "storage_unavailable"]]) {
  test(`create HTTP ${status} remains an error, never a successful duplicate warning`, async () => {
    const h = hooks();
    const api = compile("lib/portfolio-api.ts", require, async (url) => {
      if (url === "/api/securities") return { ok: true, json: async () => ({ securities: [] }) };
      if (url === "/api/portfolio/accounts") return { ok: true, json: async () => ({ accounts: [] }) };
      return { ok: false, status, json: async () => ({ error, detail: `${error}: not recorded` }) };
    });
    const mod = dialogModule(h, api);
    const originalDocument = globalThis.document;
    globalThis.document = { addEventListener() {}, removeEventListener() {} };
    try {
      const props = { onClose() {}, onCreated() { assert.fail("failed creation must not complete"); } };
      const render = () => h.render(mod.default, props);
      render();
      h.flush();
      await tick();
      nodes(render()).find((n) => n.type === mod.BuyForm).props.onChange({
        ...base({ currency: "EUR" }), security_id: "XNAS:MSFT", quantity: "1", account_id: "fidelity",
      });
      await nodes(render()).find((n) => n.type === "form").props.onSubmit({ preventDefault() {} });
      assert.match(text(render()), new RegExp(`${error}: not recorded`));
      assert.doesNotMatch(text(render()), /Movement recorded|Persistent warnings/);
      assert.ok(nodes(render()).find((n) => n.type === "form"));
    } finally {
      h.unmount();
      globalThis.document = originalDocument;
    }
  });
}

test("real correction serialization retains explicit broker EUR/FX overrides", async () => {
  const h = hooks();
  const requests = [];
  const api = compile("lib/portfolio-api.ts", require, async (url, init) => {
    requests.push({ url, body: JSON.parse(init.body) });
    return { ok: true, json: async () => ({ original: { id: "original" }, replacement: { id: "corrected" } }) };
  });
  const mod = compile("components/MovementCorrectionDialog.tsx", (id) => {
    if (id === "react") return h.react;
    if (id === "@/lib/portfolio-api") return api;
    if (id === "@/types/portfolio") return compile("types/portfolio.ts");
    if (id === "@/lib/accountDisplay") return { getAccountName: () => "Fidelity NetBenefits" };
    if (id === "@/lib/movementTypeLabel") return { getMovementTypeLabel: () => "Buy" };
    if (id === "./OptionPositionLinkPicker") return { default: () => null };
    return require(id);
  });
  const movement = {
    id: "original", account_id: "fidelity", txn_type: "BUY", security_id: "XNAS:MSFT",
    trade_date: "2026-11-30", quantity: "1.6490", ...fx.stockMovementMoney(base({ fees: "2.50" })),
  };
  const props = { movement, accounts: [], onClose() {}, onCorrected() {} };
  const render = () => h.render(mod.default, props);
  let tree = render();
  field(tree, "Correction reason * (required for audit trail)").props.onChange({ target: { value: "Broker statement EUR override" } });
  field(tree, "EUR amount").props.onChange({ target: { value: "700" } });
  field(tree, "EUR total").props.onChange({ target: { value: "1.23" } });
  field(tree, "Rate").props.onChange({ target: { value: "0.9" } });
  nodes(tree).find((n) => n.type === "select" && n.props.value === "ECB").props.onChange({ target: { value: "MANUAL" } });
  tree = render();
  await nodes(tree).find((n) => n.type === "form").props.onSubmit({ preventDefault() {} });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/portfolio/movements/original/correct");
  assert.deepEqual(requests[0].body.gross, { amount: "812.70", currency: "USD", eur_amount: "700" });
  assert.deepEqual(requests[0].body.fees, { total: "2.50", currency: "USD", total_eur: "1.23" });
  assert.deepEqual(requests[0].body.fx, { rate: "0.9", rate_source: "MANUAL" });
});

test("lookup validates observations, supports refresh, and ignores requests after context unmount", async () => {
  const h = hooks();
  const pending = [];
  const applied = [];
  const mod = dialogModule(h, { getFxRate: (...args) => new Promise((resolve) => pending.push({ args, resolve })) });
  let props = { currency: "USD", date: "2026-11-30", rate: "", onRate: (rate) => applied.push(rate) };
  const render = () => h.render(mod.FxHelper, props);
  let tree = render();
  h.flush();
  const fetch = nodes(tree).find((n) => n.type === "button").props.onClick();
  pending[0].resolve({ from_currency: "USD", to_currency: "EUR", date: "2026-11-27", rate: "0.917936479" });
  await fetch;
  assert.deepEqual(pending[0].args, ["USD", "EUR", "2026-11-30"]);
  assert.deepEqual(applied, ["0.917936479"]);
  props = { ...props, rate: applied[0] };
  tree = render();
  const refresh = nodes(tree).find((n) => n.type === "button").props.onClick();
  pending[1].resolve({ from_currency: "GBP", to_currency: "EUR", date: "2026-11-30", rate: "0.8" });
  await refresh;
  assert.equal(applied.at(-1), "");
  const stale = nodes(render()).find((n) => n.type === "button").props.onClick();
  h.unmount();
  pending[2].resolve({ from_currency: "USD", to_currency: "EUR", date: "2026-11-30", rate: "0.8" });
  await stale;
  assert.deepEqual(applied, ["0.917936479", ""]);
});
