import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { it } from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const source = readFileSync(join(root, "src/components/SettingsConfigView.tsx"), "utf8");

it("offers the pulse schedule and manual trigger in configuration", () => {
  assert.match(source, /<TaskCard title="Intraday Pulse"/);
  assert.match(source, /endpoint="\/api\/trigger\/intraday_pulse"/);
  assert.match(source, /intraday_pulse_enabled: cfg\.intraday_pulse_enabled/);
  assert.match(source, /intraday_pulse_cron: cfg\.intraday_pulse_cron/);
  assert.match(source, /last=\{cfg\.intraday_pulse_last_run\}/);
  assert.match(source, /next=\{cfg\.intraday_pulse_next_run\}/);
});
