import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";
import assert from "node:assert/strict";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(join(root, "package.json"));
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const source = readFileSync(join(root, "src/components/TechnicalEvidencePanel.tsx"), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText;
const loaded = { exports: {} };
new Function("require", "module", "exports", compiled)(require, loaded, loaded.exports);
const Panel = loaded.exports.default;
const render = (activity, agentType) => renderToStaticMarkup(React.createElement(Panel, { activity, agentType }));
const signals = (html) => Object.fromEntries(
  [...html.matchAll(/<span data-tone="([^"]+)"[^>]*>([^<]+)<\/span>/g)].map(([, tone, label]) => [label, tone]),
);

describe("Technical evidence cards", () => {
  it("leaves historic activities unchanged and shows unavailable snapshots", () => {
    assert.equal(render({}), "");
    assert.match(render({ technical_evidence: null }), /Technical evidence was unavailable/);
  });

  it("renders commentary, numeric evidence and missing values without hiding zero", () => {
    const html = render({
      technical_analysis: "RSI is low",
      technical_evidence: {
        source: "Yahoo Finance via yfinance", calculated_at: "2026-01-03T00:00:00Z",
        bar_date: "2026-01-02", price: 100, rsi: 30, sma20: 99,
        bollinger: { upper: 110, mid: 100, lower: 90, position: 0 },
        volume: { current: 0, prior_20_mean: null, ratio: null },
        levels: { support_20: 90, resistance_20: 110 },
        divergences: { rsi: "none_detected", macd: "unavailable" },
      },
    });
    for (const text of ["RSI is low", "2026-01-02", "30.00", "0.00%", "Latest 0", "Unavailable", "none detected"]) {
      assert.ok(html.includes(text), `Missing ${text}`);
    }
  });

  it("labels directional signals, extremes and unbreached levels", () => {
    const html = render({
      technical_evidence: {
        price: 100, sma20: 95, rsi: 72, rsi_previous: 69,
        macd: -1, macd_signal: 0,
        bollinger: { position: 0.95 }, volume: { ratio: 1.5 },
        levels: { support_20: 90, resistance_20: 101 },
        divergences: { rsi: "bullish", macd: "bearish" },
      },
    });
    const values = signals(html);
    assert.equal(values["Close vs SMA 20: above"], "positive");
    assert.equal(values["RSI: overbought (≥70)"], "caution");
    assert.equal(values["MACD vs signal: below"], "negative");
    assert.equal(values["Near upper band (within 10% of width)"], "near");
    assert.equal(values["Elevated volume (≥1.5× average)"], "near");
    assert.equal(values["Support: not breached"], "positive");
    assert.equal(values["Resistance: within 2%"], "near");
    assert.equal(values["RSI: bullish"], "positive");
    assert.equal(values["MACD: bearish"], "negative");
    assert.match(html, /not position profit or a prediction/);
  });

  it("warns about the option-specific assignment risk of an actual level breach", () => {
    const evidence = { price: 111, levels: { support_20: 90, resistance_20: 110 } };
    for (const agent_type of ["covered_call", "open_call_monitor"]) {
      const values = signals(render({ agent_type, technical_evidence: evidence }));
      assert.equal(values["Close above resistance"], "positive");
      assert.equal(values["Upside break may increase call assignment risk"], "caution");
      assert.equal(values["Downside break may increase put assignment risk"], undefined);
    }
    for (const agent_type of ["cash_secured_put", "open_put_monitor"]) {
      const values = signals(render({ agent_type, technical_evidence: { ...evidence, price: 89 } }));
      assert.equal(values["Close below support"], "negative");
      assert.equal(values["Downside break may increase put assignment risk"], "caution");
      assert.equal(values["Upside break may increase call assignment risk"], undefined);
    }
    assert.equal(signals(render({ technical_evidence: evidence }, "open_call_monitor"))["Upside break may increase call assignment risk"], "caution");
    assert.equal(signals(render({ agent_type: "open_call_monitor", technical_evidence: { ...evidence, price: 109 } }))["Upside break may increase call assignment risk"], undefined);
  });

  it("distinguishes changing RSI, equal values and absent evidence without inferring a signal", () => {
    const values = signals(render({ technical_evidence: {
      price: 100, sma20: 100, rsi: 45, rsi_previous: 50, macd: 2, macd_signal: 2,
      bollinger: { position: 0 }, volume: { ratio: 0 },
      levels: { support_20: 100, resistance_20: null },
      divergences: { rsi: "bullish, bearish", macd: "unavailable" },
    } }));
    assert.equal(values["Close vs SMA 20: equal"], "neutral");
    assert.equal(values["RSI: falling vs previous bar"], "negative");
    assert.equal(values["MACD vs signal: equal"], "neutral");
    assert.equal(values["At or below lower band"], "caution");
    assert.equal(values["Low volume (≤0.5× average)"], "neutral");
    assert.equal(values["Support: within 2%"], "near");
    assert.equal(values["Resistance: unavailable"], "neutral");
    assert.equal(values["RSI: mixed"], "caution");
    assert.equal(values["MACD: unavailable"], "neutral");
    const missing = signals(render({ technical_evidence: { price: null, rsi: null } }));
    assert.equal(missing["RSI: unavailable"], "neutral");
    assert.equal(missing["Support: unavailable"], "neutral");
    assert.equal(missing["Band position: unavailable"], "neutral");
  });
});
