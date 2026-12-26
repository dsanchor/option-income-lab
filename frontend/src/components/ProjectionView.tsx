"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import EconomicsTabs from "@/components/EconomicsTabs";
import MultiSelect from "@/components/MultiSelect";
import StatCard from "@/components/StatCard";
import { mergeHistoryBatch } from "@/lib/projectionHistory";
import { accountScopedUrl, projectionDefaults as defaults, restoreProjectionScenario, validProjectionDraft } from "@/lib/projectionSettings";
import { listAccounts } from "@/lib/portfolio-api";
import { getAccountName } from "@/lib/accountDisplay";
import type { BrokerAccount } from "@/types/portfolio";
import type { ProjectionReference, ProjectionRow, ProjectionScenario } from "@/types/projection";

const fields: { key: keyof ProjectionScenario; label: string; percent?: boolean }[] = [
  { key: "invested", label: "Initial invested portfolio (€)" },
  { key: "cash", label: "Initial cash, not invested (€)" },
  { key: "monthly_contribution", label: "Monthly external contribution (€)" },
  { key: "contribution_growth", label: "Annual contribution increase (%)", percent: true },
  { key: "appreciation", label: "Annual capital appreciation, excluding dividends (%)", percent: true },
  { key: "dividend_income", label: "Initial annual gross dividends (€)" },
  { key: "new_purchase_yield", label: "Gross dividend yield on new purchases (%)", percent: true },
  { key: "dividend_growth", label: "Annual organic dividend growth (%)", percent: true },
  { key: "tax_drag", label: "Effective dividend tax drag (%)", percent: true },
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
  const [ready, setReady] = useState(false);
  const [accountIds, setAccountIds] = useState<string[]>([]);
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [accountsError, setAccountsError] = useState("");
  const [reference, setReference] = useState<ProjectionReference | null>(null);
  const [referenceError, setReferenceError] = useState("");
  const [busy, setBusy] = useState(false);
  const [horizon, setHorizon] = useState("5");
  const [rows, setRows] = useState<ProjectionRow[]>([]);
  const [forecastError, setForecastError] = useState("");
  const requestId = useRef(0);
  const forecastId = useRef(0);
  const [drafts, setDrafts] = useState<Partial<Record<keyof ProjectionScenario, string>>>({});

  useEffect(() => {
    /* Restore browser-only state after hydration. */
    /* eslint-disable react-hooks/set-state-in-effect */
    try {
      const saved = localStorage.getItem("economics-projection-v1");
      if (saved) setScenario(restoreProjectionScenario(JSON.parse(saved)));
    } catch { /* Ignore invalid local settings. */ }
    setAccountIds(new URLSearchParams(window.location.search).get("account_id")?.split(",").filter(Boolean) ?? []);
    listAccounts().then((r) => setAccounts(r.accounts)).catch(() => setAccountsError("Accounts unavailable; manual scenarios remain available."));
    setReady(true);
    /* eslint-enable react-hooks/set-state-in-effect */
  }, []);
  useEffect(() => {
    try {
      if (ready) localStorage.setItem("economics-projection-v1", JSON.stringify(scenario));
    } catch { /* Storage may be disabled. */ }
  }, [ready, scenario]);

  const loadReference = useCallback(async (withHistory: boolean, previous: ProjectionReference | null = null) => {
    const id = ++requestId.current;
    setBusy(true);
    setReferenceError("");
    try {
      const query = new URLSearchParams();
      if (accountIds.length) query.set("account_id", accountIds.join(","));
      if (withHistory) {
        query.set("history", "true");
        query.set("history_offset", String(previous?.history_next_offset ?? 0));
      }
      const response = await fetch(`/api/economics/projection/reference?${query}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Reference unavailable");
      let next = data as ProjectionReference;
      if (withHistory) {
        next = mergeHistoryBatch(previous, next);
        const summaryResponse = await fetch("/api/economics/projection/history-summary", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            year: next.history_year,
            holdings: next.holdings.map(({ quantity, fx, annual }) => ({ quantity, fx, annual })),
          }),
        });
        if (!summaryResponse.ok) throw new Error("Historical summary unavailable. Retry loading history.");
        const summary = await summaryResponse.json();
        next = { ...next, history: summary.history };
      }
      if (id === requestId.current) setReference(next);
    } catch (error) {
      if (id === requestId.current) setReferenceError(error instanceof Error ? error.message : "Reference unavailable");
    } finally { if (id === requestId.current) setBusy(false); }
  }, [accountIds]);
  useEffect(() => {
    const requestCounter = requestId;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (ready) { setReference(null); void loadReference(false); }
    return () => { requestCounter.current++; };
  }, [loadReference, ready]);

  async function calculate() {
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
  }
  const history = reference?.history[horizon];
  const coveredValue = reference?.holdings.reduce((sum, h) => sum + (h.value_eur ?? 0), 0) ?? 0;
  const allPriced = !!reference?.holdings.length && reference.holdings.every((h) => h.value_eur != null);
  const historicalIncome = history?.covered_income_eur ?? 0;
  const invalidDrafts = Object.values(drafts).some((raw) => raw != null && !validProjectionDraft(raw));
  const terminal = rows.at(-1);
  const initialAvailable = (scenario.dividend_income * (1 - scenario.tax_drag) * (1 - scenario.dividend_reinvest)
    + scenario.options_income * (1 - scenario.options_reinvest)) / 12;

  return <div className="space-y-6">
    <header className="flex flex-wrap items-center justify-between gap-4"><div><h1 className="text-2xl font-semibold">Economics</h1><p className="text-text-muted">Projection · a configurable future, not a prediction</p></div><EconomicsTabs /></header>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Current holdings reference</h2>
      <p className="text-sm text-text-muted">Today’s ledger holdings, not a reconstruction of past holdings. Market values use the existing pricing cache; cash is not reliably inferred and is editable below. Select accounts to scope the reference.</p>
      <MultiSelect options={accounts.map((a) => ({ value: a.account_id, label: getAccountName(a.account_id, accounts) }))} selected={accountIds} onChange={(ids) => { window.history.replaceState(null, "", accountScopedUrl(window.location.href, ids)); setAccountIds(ids); }} allLabel="All accounts" />
      <button className={buttonClass} disabled={busy} onClick={() => void loadReference(false)}>Refresh holdings</button>
      {accountsError && <p role="alert" className="text-accent-red">{accountsError}</p>}
      {referenceError && <p role="alert" className="text-accent-red">{referenceError} You can still enter assumptions manually.</p>}
      {busy && <p>Loading reference…</p>}
      {reference && <><p className="text-xs text-text-muted">Reference as of {new Date(reference.as_of).toLocaleString()} · known values {money(coveredValue)} {allPriced ? "" : "(partial; missing prices)"}</p>
        <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Security</th><th>Shares</th><th>FIFO cost</th><th>Current value</th><th>Price date / status</th></tr></thead><tbody>{reference.holdings.map((h) => <tr key={h.security_id}><td>{h.security_id}</td><td>{h.quantity}</td><td>{money(h.cost_eur)}</td><td>{money(h.value_eur)}</td><td>{h.price_date ?? "Unavailable"} {h.price_status ?? ""}</td></tr>)}</tbody></table></div>
        {!reference.holdings.length && <p>No positive holdings in this scope.</p>}
        <button className={buttonClass} disabled={!allPriced} onClick={() => { setDrafts((d) => { const next = { ...d }; delete next.invested; return next; }); update("invested", coveredValue); }}>Use current market value</button>
      </>}
    </section>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Historical dividend reference</h2>
      <p className="text-sm text-text-muted">Yahoo gross dividends per share in provider units, complete calendar years only. Current quantities and one cached ECB FX rate per security are held fixed. Minor-unit quotes are excluded from EUR income until their dividend units can be verified. Splits, special dividends and provider gaps can distort growth; no past portfolio, deposits or realized return is reconstructed. No scrip value is treated as spendable cash.</p>
      <div className="flex flex-wrap gap-3 items-center"><button className={buttonClass} disabled={busy || !reference} onClick={() => void loadReference(true, reference?.history_loaded && reference.history_next_offset != null ? reference : null)}>{reference?.history_loaded && reference.history_next_offset != null ? "Load more history" : reference?.history_loaded ? "Reload history" : "Load history"} (up to 30 symbols per batch; cached up to 1 hour)</button><label>Horizon <select className={inputClass} value={horizon} onChange={(e) => setHorizon(e.target.value)}>{[3, 5, 10].map((n) => <option key={n} value={n}>{n} years</option>)}</select></label></div>
      {reference?.history_loaded && <><p className="text-sm">Fixed-holdings organic CAGR: <strong>{pct(history?.cagr)}</strong> ({history?.start_year}–{history?.end_year}); covered {history?.covered_symbols}/{history?.total_symbols} securities and {history?.covered_shares.toFixed(2)}/{history?.total_shares.toFixed(2)} shares. Covered end-year gross income {money(history?.covered_income_eur)}; uncovered income is unknown.</p>
        <p className="text-sm">{reference.holdings.filter((h) => h.history_status === "pending").length} securities pending history. Load more until none remain; unavailable symbols remain explicitly marked.</p>
        <p className="text-sm">Last complete-year gross income for the same covered securities: {money(historicalIncome)} (may be partial). Applying it replaces your scenario dividend assumptions.</p>
        <button className={buttonClass} disabled={history?.cagr == null || history.cagr < -1 || history.cagr > 10} onClick={() => { if (!history || history.cagr == null) return; forecastId.current++; setDrafts((d) => { const next = { ...d }; delete next.dividend_income; delete next.dividend_growth; return next; }); setScenario((s) => ({ ...s, dividend_income: historicalIncome, dividend_growth: history.cagr! })); setRows([]); }}>Apply historical assumptions</button>
        <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Security / Yahoo</th><th>Provider quote currency</th><th>Annual DPS by complete year</th><th>3y</th><th>5y</th><th>10y</th><th>Coverage / FX date</th></tr></thead><tbody>{reference.holdings.map((h) => <tr key={h.security_id}><td>{h.ticker} / {h.provider_symbol ?? "—"}</td><td>{h.quote_currency ?? "Unknown"}</td><td>{Object.entries(h.annual).map(([year, amount]) => `${year}: ${amount.toFixed(3)}`).join(" · ") || "—"}</td><td>{pct(h.growth["3"])}</td><td>{pct(h.growth["5"])}</td><td>{pct(h.growth["10"])}</td><td>{h.history_status === "pending" ? "Pending history" : h.error ?? (h.fx == null ? "FX or dividend units unavailable" : `Complete years shown · ECB ${h.fx_date ?? "date unknown"}`)}</td></tr>)}</tbody></table></div>
      </>}
    </section>
    <section className={cardClass}>
      <h2 className="text-lg font-semibold">Scenario assumptions</h2>
      <p className="text-sm text-text-muted">Dividends start gross; tax drag converts them to net. Net options income grows at its own rate and is not taxed again. New purchases use the editable gross yield (default 0%); older saved scenarios retain their former initial-income / invested-value yield when valid. Cash earns no return. Unreinvested income is treated as withdrawn and excluded from portfolio value. Contributions and reinvestments occur at month-end; annual rates compound monthly. Neither sales nor scrip are external contributions or cash income.</p>
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">{fields.map(({ key, label, percent }) => <label key={key} className="space-y-1 text-sm"><span>{label}</span><input className={inputClass} type="text" inputMode="decimal" aria-invalid={drafts[key] != null && !validProjectionDraft(drafts[key]!)} value={drafts[key] ?? String(Number((scenario[key] * (percent ? 100 : 1)).toFixed(8)))} onChange={(e) => { const raw = e.target.value; setDrafts((d) => ({ ...d, [key]: raw })); if (validProjectionDraft(raw)) update(key, Number(raw) / (percent ? 100 : 1)); else { forecastId.current++; setRows([]); } }} onBlur={() => setDrafts((d) => { if (d[key] != null && !validProjectionDraft(d[key]!)) return d; const next = { ...d }; delete next[key]; return next; })} /></label>)}<label className="space-y-1 text-sm"><span>Projection horizon</span><select className={inputClass} value={scenario.years} onChange={(e) => update("years", Number(e.target.value))}>{[5, 10, 15, 20, 30].map((n) => <option key={n} value={n}>{n} years</option>)}</select></label></div>
      {invalidDrafts && <p role="alert" className="text-accent-red">Enter a valid number in each field before calculating.</p>}
      <div className="flex flex-wrap gap-3"><button className={buttonClass} disabled={invalidDrafts} onClick={() => void calculate()}>Calculate projection</button><button className={buttonClass} onClick={() => { forecastId.current++; setDrafts({}); setScenario(defaults); setRows([]); }}>Reset scenario</button></div>
      <p className="text-xs text-text-muted">Scenario settings are stored only in this browser. Changes require Calculate; loading historical data never changes your scenario automatically.</p>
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
