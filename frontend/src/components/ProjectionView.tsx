"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import EconomicsTabs from "@/components/EconomicsTabs";
import MultiSelect from "@/components/MultiSelect";
import StatCard from "@/components/StatCard";
import { mergeHistoryBatch } from "@/lib/projectionHistory";
import {
  accountScopeKey,
  accountScopedUrl,
  confirmSavedProvenance,
  initialProjectionProvenance,
  invalidateAutoProvenance,
  isCurrentProjectionRequest,
  legacyProjectionStorageKey,
  markProjectionFieldManual,
  projectionDefaults as defaults,
  projectionStorageKey,
  requiredProjectionFields,
  restoreProjectionState,
  seedHistoricalScenario,
  validProjectionDraft,
} from "@/lib/projectionSettings";
import { listAccounts } from "@/lib/portfolio-api";
import { getAccountName } from "@/lib/accountDisplay";
import type { BrokerAccount } from "@/types/portfolio";
import type {
  ProjectionField,
  ProjectionProvenance,
  ProjectionReference,
  ProjectionRow,
  ProjectionScenario,
  ProjectionScenarioSummary,
} from "@/types/projection";

const fields: { key: keyof ProjectionScenario; label: string; percent?: boolean }[] = [
  { key: "invested", label: "Initial invested portfolio (€)" },
  { key: "cash", label: "Initial cash, not invested (€)" },
  { key: "monthly_contribution", label: "Monthly external contribution (€)" },
  { key: "contribution_growth", label: "Annual contribution increase (%)", percent: true },
  { key: "appreciation", label: "Annual capital appreciation, excluding dividends (%)", percent: true },
  { key: "dividend_income", label: "Initial annual gross dividends (€)" },
  { key: "new_purchase_yield", label: "Gross dividend yield on new purchases (%)", percent: true },
  { key: "dividend_growth", label: "Annual organic dividend growth (%)", percent: true },
  { key: "tax_drag", label: "Effective dividend deductions (withholding + fees as recorded) (%)", percent: true },
  { key: "options_income", label: "Annual net options income (€)" },
  { key: "options_growth", label: "Annual net options income growth (%)", percent: true },
  { key: "dividend_reinvest", label: "Net dividends reinvested (%)", percent: true },
  { key: "options_reinvest", label: "Net options reinvested (%)", percent: true },
  { key: "inflation", label: "Annual inflation (%)", percent: true },
];
const money = (x: number | null | undefined) => x == null || !Number.isFinite(x) ? "—" : new Intl.NumberFormat("en-US", { style: "currency", currency: "EUR", maximumFractionDigits: 0 }).format(x);
const pct = (x: number | null | undefined) => x == null || !Number.isFinite(x) ? "—" : `${(x * 100).toFixed(2)}%`;
const inputClass = "w-full rounded-[var(--radius)] border border-border bg-bg-input px-3 py-2 text-text";
const cardClass = "rounded-[var(--radius-card)] border border-border bg-bg-card p-5 space-y-4";
const buttonClass = "rounded-[var(--radius)] border border-border px-4 py-2 text-sm hover:bg-bg-hover disabled:opacity-50";

export default function ProjectionView() {
  const [scenario, setScenario] = useState<ProjectionScenario>(defaults);
  const [provenance, setProvenance] = useState<ProjectionProvenance>(initialProjectionProvenance);
  const [legacyNeedsConfirmation, setLegacyNeedsConfirmation] = useState(false);
  const [ready, setReady] = useState(false);
  const [accountIds, setAccountIds] = useState<string[]>([]);
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [accountsError, setAccountsError] = useState("");
  const [reference, setReference] = useState<ProjectionReference | null>(null);
  const [referenceError, setReferenceError] = useState("");
  const [busy, setBusy] = useState(false);
  const [horizon, setHorizon] = useState("5");
  const [scenarioSummary, setScenarioSummary] = useState<ProjectionScenarioSummary | null>(null);
  const [loadedLookback, setLoadedLookback] = useState<3 | 5 | 10 | null>(null);
  const [rows, setRows] = useState<ProjectionRow[]>([]);
  const [forecastError, setForecastError] = useState("");
  const requestId = useRef(0);
  const forecastId = useRef(0);
  const scopeRef = useRef("");
  const [drafts, setDrafts] = useState<Partial<Record<keyof ProjectionScenario, string>>>({});

  useEffect(() => {
    /* Restore browser-only state after hydration. */
    /* eslint-disable react-hooks/set-state-in-effect */
    try {
      const ids = new URLSearchParams(window.location.search).get("account_id")?.split(",").filter(Boolean) ?? [];
      const scopeKey = accountScopeKey(ids);
      scopeRef.current = scopeKey;
      setAccountIds(ids);
      const saved = localStorage.getItem(projectionStorageKey) ?? localStorage.getItem(legacyProjectionStorageKey);
      if (saved) {
        const restored = restoreProjectionState(JSON.parse(saved), scopeKey);
        setScenario(restored.scenario);
        setProvenance(restored.provenance);
        setLegacyNeedsConfirmation(restored.legacyNeedsConfirmation);
      }
    } catch { /* Ignore invalid local settings. */ }
    listAccounts().then((r) => setAccounts(r.accounts)).catch(() => setAccountsError("Accounts unavailable; manual scenarios remain available."));
    setReady(true);
    /* eslint-enable react-hooks/set-state-in-effect */
  }, []);
  useEffect(() => {
    try {
      if (ready) {
        localStorage.setItem(projectionStorageKey, JSON.stringify({
          version: 2, scenario, provenance, scopeKey: accountScopeKey(accountIds), legacyNeedsConfirmation,
        }));
        localStorage.removeItem(legacyProjectionStorageKey);
      }
    } catch { /* Storage may be disabled. */ }
  }, [accountIds, legacyNeedsConfirmation, provenance, ready, scenario]);

  const loadReference = useCallback(async () => {
    const scope = [...accountIds];
    const scopeKey = accountScopeKey(scope);
    const id = ++requestId.current;
    setBusy(true);
    setReferenceError("");
    try {
      const query = new URLSearchParams();
      if (scope.length) query.set("account_id", scope.join(","));
      const response = await fetch(`/api/economics/projection/reference?${query}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Reference unavailable");
      if (!isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) return;
      setReference(data as ProjectionReference);
    } catch (error) {
      if (isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) {
        setReferenceError(error instanceof Error ? error.message : "Reference unavailable");
      }
    } finally {
      if (isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) setBusy(false);
    }
  }, [accountIds]);
  useEffect(() => {
    const requestCounter = requestId;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (ready) { setReference(null); void loadReference(); }
    return () => { requestCounter.current++; };
  }, [loadReference, ready]);

  async function loadHistoricalScenario() {
    const scope = [...accountIds];
    const scopeKey = accountScopeKey(scope);
    const lookback = Number(horizon) as 3 | 5 | 10;
    const id = ++requestId.current;
    forecastId.current++;
    setBusy(true);
    setReferenceError("");
    setForecastError("");
    setScenarioSummary(null);
    setLoadedLookback(null);
    try {
      let merged: ProjectionReference | null = null;
      let offset: number | null = 0;
      while (offset != null) {
        const query = new URLSearchParams({ history: "true", history_offset: String(offset) });
        if (scope.length) query.set("account_id", scope.join(","));
        const response = await fetch(`/api/economics/projection/reference?${query}`);
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || "Historical reference unavailable.");
        if (!isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) return;
        const incoming = data as ProjectionReference;
        merged = mergeHistoryBatch(merged, incoming);
        setReference(merged);
        offset = incoming.history_next_offset;
      }
      if (!merged) throw new Error("Historical reference unavailable.");
      const summaryResponse = await fetch("/api/economics/projection/scenario-summary", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          year: merged.history_year,
          lookback,
          account_ids: scope,
          holdings: merged.holdings.map((holding) => ({
            quantity: holding.quantity,
            fx: holding.fx,
            annual: holding.annual,
            annual_close: holding.annual_close,
            currency: holding.currency,
            quote_currency: holding.quote_currency,
            dividend_eligible: holding.dividend_eligible,
          })),
        }),
      });
      const summary = await summaryResponse.json();
      if (!summaryResponse.ok) throw new Error(summary.error || "Historical scenario unavailable.");
      if (!isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) return;
      const scenarioHistory = summary as ProjectionScenarioSummary;
      const seeded = seedHistoricalScenario(scenario, merged, scenarioHistory, lookback);
      setReference({ ...merged, history: scenarioHistory.history });
      setScenarioSummary(scenarioHistory);
      setLoadedLookback(lookback);
      setScenario(seeded.scenario);
      setProvenance(seeded.provenance);
      setLegacyNeedsConfirmation(false);
      setDrafts({});
      setRows([]);
    } catch (error) {
      if (isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) {
        setReferenceError(error instanceof Error ? error.message : "Historical scenario unavailable.");
      }
    } finally {
      if (isCurrentProjectionRequest(id, requestId.current, scopeKey, scopeRef.current)) setBusy(false);
    }
  }

  async function calculate() {
    if (invalidDrafts || requiredMissing.length) return;
    const id = ++forecastId.current;
    setForecastError("");
    try {
      const response = await fetch("/api/economics/projection/forecast", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(scenario) });
      const data = await response.json();
      if (!response.ok) throw new Error("Invalid assumptions or forecast service unavailable. Check rates, amounts, and horizon.");
      if (id === forecastId.current) setRows(data.rows);
    } catch (error) { if (id === forecastId.current) { setRows([]); setForecastError(error instanceof Error ? error.message : "Forecast unavailable"); } }
  }
  function update(key: keyof ProjectionScenario, value: number) {
    forecastId.current++;
    setRows([]);
    setScenario((previous) => ({ ...previous, [key]: value }));
    if (key !== "years") setProvenance((previous) => markProjectionFieldManual(previous, key as ProjectionField));
  }
  const history = reference?.history[horizon];
  const coveredValue = reference?.holdings.reduce((sum, h) => sum + (h.value_eur ?? 0), 0) ?? 0;
  const allPriced = !!reference?.holdings.length && reference.holdings.every((h) => h.value_eur != null);
  const invalidDrafts = Object.values(drafts).some((raw) => raw != null && !validProjectionDraft(raw));
  const missingRequired = requiredProjectionFields(scenario, provenance, (reference?.holdings.length ?? 0) > 0);
  const requiredMissing = missingRequired;
  const terminal = rows.at(-1);
  const initialAvailable = (scenario.dividend_income * (1 - scenario.tax_drag) * (1 - scenario.dividend_reinvest)
    + scenario.options_income * (1 - scenario.options_reinvest)) / 12;

  return <div className="space-y-6">
    <header className="flex flex-wrap items-center justify-between gap-4"><div><h1 className="text-2xl font-semibold">Economics</h1><p className="text-text-muted">Projection · a configurable future, not a prediction</p></div><EconomicsTabs /></header>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Current holdings reference</h2>
      <p className="text-sm text-text-muted">Today’s ledger holdings, not a reconstruction of past holdings. Market values use the existing pricing cache; cash is not reliably inferred and is editable below. Select accounts to scope the reference.</p>
      <MultiSelect options={accounts.map((a) => ({ value: a.account_id, label: getAccountName(a.account_id, accounts) }))} selected={accountIds} onChange={(ids) => {
        requestId.current++;
        forecastId.current++;
        scopeRef.current = accountScopeKey(ids);
        window.history.replaceState(null, "", accountScopedUrl(window.location.href, ids));
        setAccountIds(ids);
        setReference(null);
        setScenarioSummary(null);
        setLoadedLookback(null);
        setRows([]);
        setProvenance((previous) => invalidateAutoProvenance(previous));
      }} allLabel="All accounts" />
      <button className={buttonClass} disabled={busy} onClick={() => {
        forecastId.current++;
        setRows([]);
        setForecastError("");
        setProvenance((previous) => invalidateAutoProvenance(previous));
        setScenarioSummary(null);
        setLoadedLookback(null);
        setReference(null);
        void loadReference();
      }}>Refresh holdings</button>
      {accountsError && <p role="alert" className="text-accent-red">{accountsError}</p>}
      {referenceError && <p role="alert" className="text-accent-red">{referenceError} You can still enter assumptions manually.</p>}
      {busy && <p>Loading reference…</p>}
      {reference && <><p className="text-xs text-text-muted">Reference as of {new Date(reference.as_of).toLocaleString()} · known values {money(coveredValue)} {allPriced ? "" : "(partial; missing prices)"}</p>
        <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Security</th><th>Shares</th><th>FIFO cost</th><th>Current value</th><th>Price date / status</th></tr></thead><tbody>{reference.holdings.map((h) => <tr key={h.security_id}><td>{h.security_id}</td><td>{h.quantity}</td><td>{money(h.cost_eur)}</td><td>{money(h.value_eur)}</td><td>{h.price_date ?? "Unavailable"} {h.price_status ?? ""}</td></tr>)}</tbody></table></div>
        {!reference.holdings.length && <p>No positive holdings in this scope.</p>}
        <button className={buttonClass} disabled={!allPriced} onClick={() => {
          forecastId.current++;
          setDrafts((d) => { const next = { ...d }; delete next.invested; return next; });
          setScenario((previous) => ({ ...previous, invested: coveredValue }));
          setProvenance((previous) => ({
            ...previous,
            invested: { status: "current", detail: `Current cached market value as of ${reference.as_of}.` },
          }));
          setRows([]);
        }}>Use current market value</button>
      </>}
    </section>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Historical source reference</h2>
      <p className="text-sm text-text-muted">Yahoo complete-calendar-year dividends and split-adjusted Close history are applied to today’s shares and one current cached ECB FX rate per security. Price growth excludes dividends and FX changes; it is not historical portfolio total return. Minor-unit dividend amounts remain excluded until verified. This does not reconstruct past holdings, deposits, or scrip cash.</p>
      {!reference?.history_loaded && <p className="text-sm text-text-muted">Load a historical scenario below to fetch every symbol batch and calculate the selected 3-, 5-, or 10-year references.</p>}
      {reference?.history_loaded && <><p className="text-sm">Fixed-holdings organic dividend CAGR: <strong>{pct(history?.cagr)}</strong> ({history?.start_year}–{history?.end_year}); covered {history?.covered_symbols}/{history?.total_symbols} securities and {history?.covered_shares.toFixed(2)}/{history?.total_shares.toFixed(2)} shares. End-year gross income {money(history?.covered_income_eur)}; partial coverage is not used to seed a full-portfolio value.</p>
        <p className="text-sm">{reference.holdings.filter((h) => h.history_status === "pending").length} securities remain pending. A loaded scenario fetches all batches (up to 30 provider symbols per request).</p>
        {scenarioSummary && <div className="space-y-1 text-sm">
          <p>Options: {scenarioSummary.options.start_year}–{scenarioSummary.options.end_year} annual net mean {money(scenarioSummary.options.average_income_eur)}; observed active-ledger range {scenarioSummary.ledger.observed_start_year ?? "unknown"}–{scenarioSummary.ledger.observed_end_year ?? "unknown"}; unlinked/undated/invalid option movements {scenarioSummary.options.unlinked_movements}/{scenarioSummary.options.undated_movements}/{scenarioSummary.options.invalid_amount_movements}.</p>
          <p>Cash-dividend deductions: {scenarioSummary.dividend_deductions.available ? `${pct(scenarioSummary.dividend_deductions.rate)} of gross` : "incomplete; manual assumption required when dividend income is positive"}; includes recorded withholding and fees.</p>
          <p>Historical scenario seeded from {loadedLookback ?? "—"} completed calendar years. Options and dividend deductions use that full-year window; dividend/price CAGR uses endpoint years.</p>
        </div>}
        <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Security / Yahoo</th><th>Provider quote currency</th><th>Complete-year DPS</th><th>Year-end Close</th><th>3y / 5y / 10y DPS growth</th><th>Coverage / FX date</th></tr></thead><tbody>{reference.holdings.map((h) => <tr key={h.security_id}><td>{h.ticker} / {h.provider_symbol ?? "—"}</td><td>{h.quote_currency ?? "Unknown"}</td><td>{Object.entries(h.annual).map(([year, amount]) => `${year}: ${amount.toFixed(3)}`).join(" · ") || "—"}</td><td>{Object.entries(h.annual_close).map(([year, price]) => `${year}: ${price.toFixed(2)}`).join(" · ") || "—"}</td><td>{pct(h.growth["3"])} / {pct(h.growth["5"])} / {pct(h.growth["10"])}</td><td>{h.history_status === "pending" ? "Pending history" : h.error ?? (h.fx == null ? "FX or currency unavailable" : `Complete years · ECB ${h.fx_date ?? "date unknown"}${h.dividend_eligible ? "" : " · dividends excluded: minor-unit quote"}`)}</td></tr>)}</tbody></table></div>
      </>}
    </section>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Scenario assumptions</h2>
      <p className="text-sm text-text-muted">Load reseeds all assumptions from history; afterward every field remains editable. Dividends start gross and observed cash-dividend deductions (withholding plus fees as recorded) convert them to net. Options cash flows are already net. New-purchase yield is a labeled proxy from current holdings when full coverage exists. Unreinvested income is withdrawn; contributions and reinvestments occur at month-end. BUY−SELL is never treated as external deposits.</p>
      <div className="flex flex-wrap items-end gap-3">
        <label className="space-y-1 text-sm"><span>Historical scenario lookback</span><select className={inputClass} disabled={busy} value={horizon} onChange={(e) => setHorizon(e.target.value)}>{[3, 5, 10].map((n) => <option key={n} value={n}>{n} complete years</option>)}</select></label>
        <button className={buttonClass} disabled={busy} onClick={() => void loadHistoricalScenario()}>Load historical scenario</button>
      </div>
      <p className="text-xs text-text-muted">Loads every current-holding Yahoo batch, current cached prices/FX, and account-scoped option/dividend ledger history. Historical price CAGR is split-adjusted and excludes dividends; it is not portfolio total return. The scenario lookback is separate from the projection horizon.</p>
      {legacyNeedsConfirmation && <div className="rounded border border-border p-3 text-sm"><p>Saved values predate provenance tracking. Confirm them explicitly before calculating, or load a new historical scenario.</p><button className={buttonClass} onClick={() => { setProvenance(confirmSavedProvenance()); setLegacyNeedsConfirmation(false); }}>Confirm saved assumptions</button></div>}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">{fields.map(({ key, label, percent }) => {
        const fieldKey = key as ProjectionField;
        const required = missingRequired.includes(fieldKey);
        const invalid = drafts[key] != null && !validProjectionDraft(drafts[key]!);
        const source = provenance[fieldKey];
        return <label key={key} className="space-y-1 text-sm">
          <span>{label}{required ? " · required" : ""}</span>
          <input className={`${inputClass}${required || invalid ? " border-accent-red" : ""}`} type="text" inputMode="decimal" disabled={busy} aria-invalid={required || invalid} value={drafts[key] ?? String(Number((scenario[key] * (percent ? 100 : 1)).toFixed(8)))} onChange={(e) => { const raw = e.target.value; setDrafts((d) => ({ ...d, [key]: raw })); if (validProjectionDraft(raw)) update(key, Number(raw) / (percent ? 100 : 1)); else { forecastId.current++; setRows([]); } }} onBlur={() => setDrafts((d) => { if (d[key] != null && !validProjectionDraft(d[key]!)) return d; const next = { ...d }; delete next[key]; return next; })} />
          <small className={required ? "text-accent-red" : "text-text-muted"}>{source.status}: {source.detail}</small>
        </label>;
      })}<label className="space-y-1 text-sm"><span>Projection horizon</span><select className={inputClass} disabled={busy} value={scenario.years} onChange={(e) => update("years", Number(e.target.value))}>{[5, 10, 15, 20, 30].map((n) => <option key={n} value={n}>{n} years</option>)}</select></label></div>
      {invalidDrafts && <p role="alert" className="text-accent-red">Enter a valid number in each field before calculating.</p>}
      {missingRequired.length > 0 && <p role="alert" className="text-accent-red">Resolve required assumptions or enter 0 when appropriate: {missingRequired.map((key) => fields.find((item) => item.key === key)?.label ?? key).join(", ")}.</p>}
      <div className="flex flex-wrap gap-3"><button className={buttonClass} disabled={invalidDrafts || missingRequired.length > 0 || busy} onClick={() => void calculate()}>Calculate projection</button><button className={buttonClass} disabled={busy} onClick={() => { forecastId.current++; setDrafts({}); setScenario(defaults); setProvenance(initialProjectionProvenance()); setScenarioSummary(null); setLoadedLookback(null); setLegacyNeedsConfirmation(false); setRows([]); }}>Reset scenario</button></div>
      <p className="text-xs text-text-muted">Scenario and field provenance are stored only in this browser and scoped to the selected accounts. Optional unavailable inputs default to editable 0 assumptions. Explicitly enter 0 for required fields when that is your assumption.</p>
      {forecastError && <p role="alert" className="text-accent-red">{forecastError}</p>}
    </section>
    {terminal && <section className={cardClass}>
      <h2 className="text-lg font-semibold">Projected outcomes</h2>
      <p className="text-sm text-text-muted">Income charts and tables show annual flows; monthly equivalents are the year’s total divided by 12, not year-end run-rates. Cards compare year {terminal.year} averages with initial monthly run-rates. Portfolio value is at year-end. Dividends are net after tax, options are already net, and available income excludes reinvested amounts. Real available income is inflation-adjusted. These are scenarios, not guarantees.</p>
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard label={`Portfolio · end of year ${terminal.year}`} value={terminal.portfolio} prefix="€" tone="blue" hint={`Initially ${money(scenario.invested + scenario.cash)}`} />
        <StatCard label={`Net dividends / month · year ${terminal.year} average`} value={terminal.dividends / 12} prefix="€" tone="green" hint={`Initial monthly run-rate ${money(scenario.dividend_income * (1 - scenario.tax_drag) / 12)}`} />
        <StatCard label={`Net options / month · year ${terminal.year} average`} value={terminal.options / 12} prefix="€" tone="orange" hint={`Initial monthly run-rate ${money(scenario.options_income / 12)}`} />
        <StatCard label={`Available / month · year ${terminal.year} average`} value={terminal.monthly_available} prefix="€" tone="purple" hint={`Initial monthly run-rate ${money(initialAvailable)}`} />
      </div>
      <div className="h-72"><ResponsiveContainer width="100%" height="100%"><LineChart data={rows}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="year" /><YAxis /><Tooltip /><Legend /><Line type="monotone" dataKey="portfolio" name="Portfolio value" stroke="#5b61ff" dot={false} /><Line type="monotone" dataKey="contributions" name="External contributions" stroke="#00c493" dot={false} /><Line type="monotone" dataKey="reinvested" name="Reinvested income" stroke="#ff9416" dot={false} /></LineChart></ResponsiveContainer></div>
      <div className="h-72"><ResponsiveContainer width="100%" height="100%"><LineChart data={rows}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="year" /><YAxis /><Tooltip /><Legend /><Line type="monotone" dataKey="dividends" name="Annual net dividends" stroke="#5b61ff" dot={false} /><Line type="monotone" dataKey="options" name="Annual net options" stroke="#ff9416" dot={false} /><Line type="monotone" dataKey="available" name="Annual available after reinvestment" stroke="#00c493" dot={false} /></LineChart></ResponsiveContainer></div>
      <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr>{["Year", "Portfolio", "Dividends net", "Options net", "Available / year", "Available / month avg", "Real available / year", "Original base income", "Original organic growth", "Contribution income", "Reinvestment income", "External cumulative", "Reinvested cumulative", "Capital growth cumulative"].map((h) => <th key={h} className="pr-4">{h}</th>)}</tr></thead><tbody>{rows.map((r) => <tr key={r.year}><td>{r.year}</td>{[r.portfolio, r.dividends, r.options, r.available, r.monthly_available, r.real_available, r.original_base_income, r.organic_growth_income, r.contribution_income, r.reinvestment_income, r.contributions, r.reinvested, r.appreciation].map((n, i) => <td key={i} className="pr-4 whitespace-nowrap">{money(n)}</td>)}</tr>)}</tbody></table></div>
      <p className="text-xs text-text-muted">Net dividend origins reconcile exactly: original base plus its organic growth (negative for cuts), contribution income and reinvestment income. Purchase-origin amounts include their own subsequent organic growth. Options income is separate. Capital growth excludes dividends.</p>
    </section>}
  </div>;
}
