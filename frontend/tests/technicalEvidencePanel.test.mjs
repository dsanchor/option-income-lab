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
const render = (activity) => renderToStaticMarkup(React.createElement(Panel, { activity }));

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
});
