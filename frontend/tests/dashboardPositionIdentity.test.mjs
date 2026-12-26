import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const source = (path) => readFileSync(join(root, path), "utf8");
const tables = source("src/components/DashboardAgentTables.tsx");
const types = source("src/types/dashboard.ts");

describe("dashboard position monitor identity contract", () => {
  it("renders every backend position row without symbol-level deduplication", () => {
    assert.match(tables, /agent\.rows\.map\(\(row\) =>/);
    assert.match(tables, /key=\{row\.key\}/);
    assert.doesNotMatch(tables, /new Map\([^)]*row\.symbol/);
  });

  it("preserves stable position identity on monitor rows", () => {
    assert.match(types, /position_id\?: string \| null/);
    assert.match(tables, /data-position-id=\{row\.position_id \|\| undefined\}/);
  });

  it("renders missing per-position monitor data explicitly", () => {
    assert.match(tables, /row\.assignment_risk \?/);
    assert.match(tables, /row\.delta != null \? row\.delta\.toFixed\(2\) : "—"/);
    assert.match(tables, /row\.pnl_pct != null \?/);
    assert.match(tables, /if \(paused \|\| !items \|\| items\.length === 0\) return <>—<\/>/);
  });

  it("keys recent activities by activity identity when available", () => {
    assert.match(tables, /key=\{act\.id \|\| `\$\{act\.timestamp \|\| "activity"\}-\$\{i\}`\}/);
  });

  it("only adds pulse to monitor tables and isolates its button from row navigation", () => {
    assert.match(tables, /\{isPM && <th className=\{TH\}>Pulse<\/th>\}/);
    assert.match(tables, /event\.stopPropagation\(\); setPulseRow\(row\)/);
    assert.match(tables, /AccessibleDialog titleId="pulse-dialog-title"/);
    assert.match(tables, /original activity/);
  });

  it("opens the correct monitor pulse without triggering row navigation", () => {
    const require = createRequire(import.meta.url);
    const ts = require("typescript");
    const updates = [];
    const navigations = [];
    const exports = {};
    const compiled = ts.transpileModule(tables, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const load = (name) => {
      if (name === "react") return { useState: () => [null, (value) => updates.push(value)] };
      if (name === "next/navigation") return { useRouter: () => ({ push: (url) => navigations.push(url) }) };
      if (name === "react/jsx-runtime") return require(name);
      if (name === "@/lib/format") return { timeAgo: () => "" };
      if (name === "@/lib/badges") return new Proxy({}, { get: () => () => ({}) });
      return { default: () => null };
    };
    new Function("require", "exports", compiled)(load, exports);
    const row = {
      key: "position-1", symbol: "MSFT", display: "MSFT CALL", position_id: "position-1",
      pulse: { state: "improving", level: 2, components: {} },
    };
    const tree = exports.default({
      tables: [
        { key: "open_call_monitor", label: "Call Monitor", is_position_monitor: true, rows: [row] },
        { key: "covered_call", label: "Covered Call", is_position_monitor: false, rows: [row] },
      ],
    });
    const buttons = [];
    function visit(node) {
      if (Array.isArray(node)) return node.forEach(visit);
      if (!node || typeof node !== "object") return;
      if (node.type === "button" && node.props["aria-label"]?.startsWith("Pulse details")) buttons.push(node);
      visit(node.props?.children);
    }
    visit(tree);
    assert.equal(buttons.length, 1, "watchlist tables must not show pulse controls");
    assert.equal(buttons[0].props.children, "▲▲");
    let stopped = false;
    buttons[0].props.onClick({ stopPropagation: () => { stopped = true; } });
    assert.equal(stopped, true);
    assert.deepEqual(updates, [row]);
    assert.deepEqual(navigations, []);
  });
});
