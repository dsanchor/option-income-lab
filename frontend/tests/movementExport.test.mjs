import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import {
  prepareMovementExport,
  downloadMovementExport,
} from "../src/lib/movementExport.ts";

const originalFetch = globalThis.fetch;
const originalDocument = globalThis.document;
const originalCreate = URL.createObjectURL;
const originalRevoke = URL.revokeObjectURL;

afterEach(() => {
  globalThis.fetch = originalFetch;
  globalThis.document = originalDocument;
  URL.createObjectURL = originalCreate;
  URL.revokeObjectURL = originalRevoke;
});

function payload(overrides = {}) {
  return {
    csv: "\ufeffmovements_version;source_movement_id\r\n1;first\r\n",
    filename: "movements-v1.csv",
    count: 73, matched_count: 72, linked_added_count: 1,
    completed_groups: [{ kind: "transfer", id: "trf_source", added_count: 1 }],
    scope: "ACTIVE movements only",
    ...overrides,
  };
}

describe("complete movements CSV export", () => {
  it("full export ignores every current filter and never sends page limits", async () => {
    const calls = [];
    globalThis.fetch = async (url, init) => {
      calls.push({ url, init });
      return Response.json(payload());
    };
    const result = await prepareMovementExport("all", {
      account_id: "one-account", txn_type: "BUY", symbol_query: "MSFT",
      date_from: "2026-09-01", date_to: "2026-09-30",
    });
    assert.equal(result.count, 73);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/api/portfolio/movements/export?scope=all");
    assert.equal(calls[0].init.cache, "no-store");
  });

  it("filtered export sends the exact Dividend, symbol, date and account controls", async () => {
    let request;
    globalThis.fetch = async (url) => {
      request = new URL(url, "http://local");
      return Response.json(payload());
    };
    const result = await prepareMovementExport("filtered", {
      account_id: "acct 1", txn_type: "DIVIDEND", symbol_query: "Alpha",
      date_from: "2026-09-01", date_to: "2026-09-30",
    });
    assert.deepEqual(Object.fromEntries(request.searchParams), {
      scope: "filtered", account_id: "acct 1", txn_type: "DIVIDEND", symbol_query: "Alpha",
      date_from: "2026-09-01", date_to: "2026-09-30",
    });
    assert.equal(result.linked_added_count, 1);
    assert.equal(result.completed_groups[0].id, "trf_source");
  });

  for (const response of [
    () => Response.json({ detail: "Ledger unavailable" }, { status: 503 }),
    () => Response.json(payload({ count: 1 })),
    () => Response.json(payload({ csv: undefined })),
    () => Response.json(payload({ linked_added_count: -1 })),
    () => new Response("{truncated", { status: 200 }),
  ]) {
    it("does not download a failed or incomplete response", async () => {
      let downloaded = false;
      globalThis.fetch = async () => response();
      URL.createObjectURL = () => { downloaded = true; return "blob:unexpected"; };
      await assert.rejects(prepareMovementExport("all"));
      assert.equal(downloaded, false);
    });
  }

  it("downloads only an explicitly accepted complete result without changing its bytes", async () => {
    let blob, clicked = false;
    const anchor = { click() { clicked = true; } };
    globalThis.document = { createElement: () => anchor };
    URL.createObjectURL = (value) => { blob = value; return "blob:movements"; };
    URL.revokeObjectURL = () => {};
    const result = payload();
    downloadMovementExport(result);
    assert.equal(clicked, true);
    assert.equal(anchor.download, "movements-v1.csv");
    assert.equal(Buffer.from(await blob.arrayBuffer()).toString("utf8"), result.csv);
  });

  it("toolbar discloses active-only scope/group completion before download; conflicts disable commit", () => {
    const table = fs.readFileSync(new URL("../src/components/PortfolioMovementsTable.tsx", import.meta.url), "utf8");
    const preview = fs.readFileSync(new URL("../src/components/ImportPreview.tsx", import.meta.url), "utf8");
    assert.match(table, /Export all active movements/);
    assert.match(table, /Export current filters \(all pages\)/);
    assert.match(table, /linked group members outside the filters/);
    assert.match(table, /preparedExportKey === exportKey/);
    assert.match(table, /downloadMovementExport\(readyExport\)/);
    assert.match(preview, /blockers\.length > 0/);
    assert.match(preview, /disabled=\{committing \|\| blockers\.length > 0/);
  });
});
