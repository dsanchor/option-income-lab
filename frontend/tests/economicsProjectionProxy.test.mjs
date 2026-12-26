import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import ts from "typescript";

const require = createRequire(import.meta.url);
const source = readFileSync(new URL("../src/app/api/economics/projection/[kind]/route.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function loadProxy(fetch) {
  const exports = {};
  runInNewContext(compiled, {
    exports,
    fetch,
    URL,
    require: (name) => name === "@/lib/api"
      ? { API_BASE_URL: "http://projection-backend" }
      : require(name),
  });
  return exports;
}

const context = (kind) => ({ params: Promise.resolve({ kind }) });

test("reference proxy preserves account scope and explicit historical loading", async () => {
  const calls = [];
  const route = loadProxy(async (url, options) => {
    calls.push({ url, options });
    return Response.json({ history_loaded: true, holdings: [] });
  });
  const response = await route.GET(
    new Request("http://frontend/api/economics/projection/reference?account_id=a%2Cb&history=true"),
    context("reference"),
  );
  assert.equal(response.status, 200);
  assert.equal((await response.json()).history_loaded, true);
  assert.equal(calls[0].url, "http://projection-backend/api/economics/projection/reference?account_id=a%2Cb&history=true");
  assert.equal(calls[0].options.method, "GET");
  assert.equal(calls[0].options.cache, "no-store");
  assert.equal(calls[0].options.body, undefined);
});

test("forecast proxy passes scenario unchanged and preserves backend validation errors", async () => {
  const scenario = { years: 7, invested: 1234, dividend_income: 70 };
  const detail = { detail: [{ loc: ["body", "years"], msg: "Unsupported horizon" }] };
  const route = loadProxy(async (_url, options) => {
    assert.equal(options.method, "POST");
    assert.deepEqual(JSON.parse(options.body), scenario);
    return Response.json(detail, { status: 422 });
  });
  const response = await route.POST(
    new Request("http://frontend/api/economics/projection/forecast", {
      method: "POST",
      body: JSON.stringify(scenario),
    }),
    context("forecast"),
  );
  assert.equal(response.status, 422);
  assert.deepEqual(await response.json(), detail);
});

test("historical scenario proxy preserves lookback and account selection", async () => {
  const request = { year: 2026, lookback: 5, account_ids: ["a", "b"], holdings: [] };
  const result = { options: { average_income_eur: 120 }, dividend_deductions: { available: false } };
  const route = loadProxy(async (url, options) => {
    assert.equal(url, "http://projection-backend/api/economics/projection/scenario-summary");
    assert.equal(options.method, "POST");
    assert.deepEqual(JSON.parse(options.body), request);
    return Response.json(result);
  });
  const response = await route.POST(
    new Request("http://frontend/api/economics/projection/scenario-summary", {
      method: "POST",
      body: JSON.stringify(request),
    }),
    context("scenario-summary"),
  );
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), result);
});

test("unsupported projection operations cannot reach the backend", async () => {
  let calls = 0;
  const route = loadProxy(async () => {
    calls++;
    return Response.json({});
  });
  const request = new Request("http://frontend/api/economics/projection/reference");
  assert.equal((await route.GET(request, context("delete"))).status, 404);
  assert.equal((await route.GET(request, context("forecast"))).status, 405);
  assert.equal(calls, 0);
});

test("backend outage returns an error rather than a successful empty projection", async () => {
  const route = loadProxy(async () => { throw new Error("Connection refused"); });
  const response = await route.GET(
    new Request("http://frontend/api/economics/projection/reference"),
    context("reference"),
  );
  assert.equal(response.status, 502);
  assert.deepEqual(await response.json(), { error: "Projection service unavailable" });
});
