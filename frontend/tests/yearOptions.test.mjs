import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/yearOptions.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const loaded = { exports: {} };
new Function("module", "exports", compiled)(loaded, loaded.exports);
const { yearOptions } = loaded.exports;

describe("Economics year options", () => {
  it("adds the current year at rollover before there are any new movements", () => {
    assert.deepEqual(yearOptions([2026, 2025], "", new Date(2026, 11, 31)), [2026, 2025]);
    assert.deepEqual(yearOptions([2026, 2025], "", new Date(2027, 0, 1)), [2027, 2026, 2025]);
    assert.deepEqual(yearOptions([2026, 2025], "", new Date(2028, 0, 1)), [2028, 2026, 2025]);
  });

  it("offers the current year while loading or when the report is empty", () => {
    assert.deepEqual(yearOptions([], "", new Date(2027, 0, 1)), [2027]);
  });

  it("keeps selected years and historical/future years sorted without duplicates", () => {
    const available = [2025, 2027, 2025, 2028];
    assert.deepEqual(yearOptions(available, "2024", new Date(2027, 0, 1)), [2028, 2027, 2025, 2024]);
    assert.deepEqual(available, [2025, 2027, 2025, 2028]);
    for (const selected of ["", "All Years", "0", "2027junk"]) {
      assert.deepEqual(yearOptions([2026], selected, new Date(2027, 0, 1)), [2027, 2026]);
    }
  });

  for (const view of ["EconomicsView", "EconomicsOverviewView", "DividendsView"]) {
    it(`${view} renders its dropdown using the shared year options`, () => {
      const source = readFileSync(new URL(`../src/components/${view}.tsx`, import.meta.url), "utf8");
      assert.match(source, /const yearOptions = getYearOptions\(data\?\.filters\.years \?\? \[\], year\)/);
      assert.match(source, /yearOptions\.map\(/);
    });
  }
});
