"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import EconomicsTabs from "@/components/EconomicsTabs";
import MultiSelect from "@/components/MultiSelect";
import Reveal from "@/components/Reveal";
import StatCard from "@/components/StatCard";
import AccountBadge from "@/components/AccountBadge";
import { getAccountName } from "@/lib/accountDisplay";
import { yearOptions as getYearOptions } from "@/lib/yearOptions";
import { listAccounts } from "@/lib/portfolio-api";
import { averageCompletedMonthsExcludingZero, averageLastNExcludingZero } from "@/lib/format";
import type { BrokerAccount } from "@/types/portfolio";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type {
  DividendPosition,
  DividendsBySymbolRow,
  DividendsCumulativeRow,
  DividendsMonthlyRow,
  DividendsReport,
  DividendsSummary,
  DividendsYearlyRow,
  ScripDividendCoverage,
} from "@/types/economics";

const MONTHS = [
  { value: "1", label: "Jan" },
  { value: "2", label: "Feb" },
  { value: "3", label: "Mar" },
  { value: "4", label: "Apr" },
  { value: "5", label: "May" },
  { value: "6", label: "Jun" },
  { value: "7", label: "Jul" },
  { value: "8", label: "Aug" },
  { value: "9", label: "Sep" },
  { value: "10", label: "Oct" },
  { value: "11", label: "Nov" },
  { value: "12", label: "Dec" },
];

const YEAR_MONTH_CAPTION = "Shows all years · filtered by symbol/account only, not by Year/Month.";
const LINE_COLORS = ["#5b61ff", "#00c493", "#ff9416", "#c084fc", "#38bdf8", "#f43f5e"];
const EMPTY_MONTHLY_ROWS: DividendsMonthlyRow[] = [];
const EMPTY_YEARLY_ROWS: DividendsYearlyRow[] = [];
const EMPTY_CUMULATIVE_ROWS: DividendsCumulativeRow[] = [];

const eur = (value: number | null | undefined) =>
  new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "EUR",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(value ?? 0));

const nativeCurrency = (value: number | null | undefined, currencyCode: string | null | undefined) =>
  new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: currencyCode || "EUR",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(value ?? 0));

const signedColor = (value: number) => (value >= 0 ? "text-accent-green" : "text-accent-red");
const amountOrZero = (value: number | null | undefined) => Number(value ?? 0);

function formatMonthLabel(value: string) {
  const [year, month] = value.split("-");
  const date = new Date(Number(year), Number(month) - 1, 1);
  return Number.isNaN(date.getTime())
    ? value
    : new Intl.DateTimeFormat("en-US", { month: "short", year: "numeric" }).format(date);
}

function parseYearMonth(value: string) {
  const [year, month] = value.split("-");
  return { year: Number(year), month: Number(month) };
}

function readInitialDividendFilters() {
  const fallbackYear = String(new Date().getFullYear());
  if (typeof window === "undefined") {
    return {
      year: fallbackYear,
      months: [] as string[],
      symbols: [] as string[],
      accountIds: [] as string[],
    };
  }
  const params = new URLSearchParams(window.location.search);
  return {
    year: params.get("year") ?? fallbackYear,
    months: params.get("month")?.split(",").filter(Boolean) ?? [],
    symbols: params.get("symbol")?.split(",").filter(Boolean) ?? [],
    accountIds: params.get("account_id")?.split(",").filter(Boolean) ?? [],
  };
}

function compareValues(a: unknown, b: unknown): number {
  const left = a ?? "";
  const right = b ?? "";
  if (typeof left === "number" && typeof right === "number") return left - right;
  const leftDate = Date.parse(String(left));
  const rightDate = Date.parse(String(right));
  if (!Number.isNaN(leftDate) && !Number.isNaN(rightDate)) return leftDate - rightDate;
  return String(left).localeCompare(String(right));
}

function getNetDividendsReceived(summary: DividendsSummary) {
  return Number.isFinite(summary.total_dividends_eur)
    ? summary.total_dividends_eur
    : summary.total_net_eur;
}

type DividendsNetRow = {
  net_eur: number;
  cash_net?: number | null;
  total_net?: number | null;
  total_dividends_eur?: number;
};

function getCashNet(row: DividendsNetRow) {
  return amountOrZero(row.cash_net ?? row.net_eur);
}

function getTotalNet(row: DividendsNetRow) {
  return amountOrZero(row.total_dividends_eur ?? row.total_net ?? row.net_eur);
}

function getCumulativeTotalNet(row: DividendsCumulativeRow) {
  return amountOrZero(
    row.cumulative_total_net_eur ?? row.total_net ?? row.cumulative_net_eur,
  );
}

function scripCoverageTitle(row: Pick<
  ScripDividendCoverage,
  "scrip_valuation_status" | "scrip_events_total" | "scrip_events_valued" | "scrip_events_unvalued"
>) {
  if (row.scrip_valuation_status === "NOT_APPLICABLE") return "No scrip dividend events in scope";
  return `${row.scrip_events_valued} of ${row.scrip_events_total} scrip events valued${
    row.scrip_events_unvalued ? `; ${row.scrip_events_unvalued} unavailable` : ""
  }`;
}

function PartialBadge({ coverage }: { coverage: ScripDividendCoverage }) {
  if (!coverage.total_dividends_is_partial) return null;
  return (
    <span
      className="rounded-[var(--radius-pill)] border border-accent-orange/40 bg-accent-orange/10 px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide text-accent-orange"
      title={scripCoverageTitle(coverage)}
    >
      Partial
    </span>
  );
}

function NullableAmount({ value }: { value: number | null | undefined }) {
  return value == null || !Number.isFinite(value) ? <span className="text-text-muted">—</span> : <>{eur(value)}</>;
}

function resolveDividendSortValue(
  row: (DividendsBySymbolRow | DividendsYearlyRow | DividendPosition) & DividendsNetRow,
  sortKey: string,
) {
  if (sortKey === "total_net") return getTotalNet(row);
  if (sortKey === "yoc_pct") return (row as Partial<DividendsBySymbolRow>).yoc_pct ?? -Infinity;
  return (row as unknown as Record<string, unknown>)[sortKey];
}

function ChartTooltip({
  active,
  payload,
  label,
}: {
  active?: boolean;
  payload?: { name?: string; value?: number; color?: string }[];
  label?: string;
}) {
  if (!active || !payload?.length) return null;
  return (
    <div className="rounded-[10px] border border-border bg-bg-card px-3 py-2 text-xs shadow-lg">
      {label && <div className="mb-1 font-medium text-text">{label}</div>}
      {payload.map((entry, index) => (
        <div key={`${entry.name}-${index}`} className="flex items-center gap-2">
          <span className="inline-block h-2 w-2 rounded-sm" style={{ background: entry.color }} />
          <span className="text-text-muted">{entry.name}</span>
          <span className="ml-auto font-mono text-text">{eur(Number(entry.value ?? 0))}</span>
        </div>
      ))}
    </div>
  );
}

function SummaryRow({ summary, monthly }: { summary: DividendsSummary; monthly: DividendsMonthlyRow[] }) {
  const netDividendsReceived = getNetDividendsReceived(summary);
  const cashDividends = summary.cash_net ?? summary.total_net_eur;
  const scripDividends = summary.scrip_dividends_eur;
  const totalGross = Number.isFinite(summary.total_gross_eur) ? summary.total_gross_eur : undefined;
  const totalWithholding = Number.isFinite(summary.total_withholding_eur)
    ? summary.total_withholding_eur
    : undefined;
  const effectiveWithholding = Number.isFinite(summary.effective_withholding_pct)
    ? summary.effective_withholding_pct
    : undefined;
  const avgLast12 = averageLastNExcludingZero(monthly.map((row) => getTotalNet(row)), 12);
  const avgLast6 = averageCompletedMonthsExcludingZero(monthly, getTotalNet, 6);
  const avgLast3 = averageCompletedMonthsExcludingZero(monthly, getTotalNet, 3);
  const cards = [
    {
      label: "Avg Monthly Total (last 12mo)",
      value: avgLast12 ?? undefined,
      prefix: "€",
      suffix: "",
      decimals: 2,
      tone: ((avgLast12 ?? 0) >= 0 ? "green" : "red") as "green" | "red",
      hint: `6m: ${avgLast6 === null ? "—" : eur(avgLast6)} · 3m: ${avgLast3 === null ? "—" : eur(avgLast3)}`,
    },
    {
      label: "Cash Yield on Cost",
      value: summary.portfolio_yoc_pct ?? undefined,
      prefix: "",
      suffix: "%",
      decimals: 2,
      tone: "green" as const,
      hint: "Annualized on current cost basis, held positions only",
    },
  ];

  return (
    <div
      className="grid items-stretch gap-4 lg:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)]"
      data-testid="dividends-summary-grid"
    >
      <Reveal index={0} className="h-full">
        <section
          className="surface card-hover relative flex h-full flex-col overflow-hidden p-5"
          aria-labelledby="total-dividends-label"
          data-testid="total-dividends-card"
        >
          <span
            className="absolute inset-y-0 left-0 w-1"
            style={{ background: "var(--grad-green)" }}
            aria-hidden
          />
          <div className="flex items-center gap-2">
            <div id="total-dividends-label" className="text-xs uppercase tracking-wide text-text-muted">
              Total Dividends
            </div>
            <PartialBadge coverage={summary} />
          </div>
          <div
            className={`mt-2 font-mono text-3xl font-semibold tracking-tight ${
            netDividendsReceived == null ? "text-text-muted" : signedColor(netDividendsReceived)
            }`}
            aria-label={netDividendsReceived == null
              ? "Net dividends received unavailable"
              : `Net dividends received ${eur(netDividendsReceived)}`}
          >
            {netDividendsReceived == null ? "—" : eur(netDividendsReceived)}
          </div>
          <dl className="mt-5 grid grid-cols-1 divide-y divide-border border-t border-border sm:grid-cols-2 sm:divide-x sm:divide-y-0">
            <div className="py-3 sm:px-3 sm:first:pl-0">
              <dt
                className="text-[11px] uppercase tracking-wide text-text-muted"
                aria-label="Cash Dividends Net"
              >
                Cash Dividends (Net)
              </dt>
              <dd className={`mt-1 font-mono text-sm font-medium ${signedColor(cashDividends)}`}>
                {eur(cashDividends)}
              </dd>
            </div>
            <div className="py-3 sm:px-3 sm:last:pr-0" title={scripCoverageTitle(summary)}>
              <dt
                className="text-[11px] uppercase tracking-wide text-text-muted"
                aria-label="Scrip Dividends Economic Value"
              >
                Scrip Dividends (Economic Value)
              </dt>
              <dd className={`mt-1 font-mono text-sm font-medium ${
                scripDividends == null ? "text-text-muted" : signedColor(scripDividends)
              }`}>
                <NullableAmount value={scripDividends} />
              </dd>
            </div>
          </dl>
          <dl className="grid grid-cols-1 divide-y divide-border border-t border-border sm:grid-cols-3 sm:divide-x sm:divide-y-0">
            <div className="py-3 sm:px-3 sm:first:pl-0">
              <dt className="text-[11px] uppercase tracking-wide text-text-muted">Total Gross</dt>
              <dd className={`mt-1 font-mono text-sm font-medium ${
                totalGross == null ? "text-text-muted" : "text-accent-blue"
              }`}>
                {totalGross == null ? "—" : eur(totalGross)}
              </dd>
            </div>
            <div className="py-3 sm:px-3">
              <dt className="text-[11px] uppercase tracking-wide text-text-muted">Total Withholding</dt>
              <dd className={`mt-1 font-mono text-sm font-medium ${
                totalWithholding == null ? "text-text-muted" : "text-accent-orange"
              }`}>
                {totalWithholding == null ? "—" : eur(totalWithholding)}
              </dd>
            </div>
            <div className="py-3 sm:px-3 sm:last:pr-0">
              <dt className="text-[11px] uppercase tracking-wide text-text-muted">Effective Withholding</dt>
              <dd className={`mt-1 font-mono text-sm font-medium ${
                effectiveWithholding == null ? "text-text-muted" : "text-accent-red"
              }`}>
                {effectiveWithholding == null ? "—" : `${effectiveWithholding.toFixed(2)}%`}
              </dd>
            </div>
          </dl>
        </section>
      </Reveal>
      <div
        className="grid grid-cols-1 items-stretch gap-4 sm:grid-cols-2 lg:grid-cols-1"
        data-testid="dividends-sibling-cards"
      >
        {cards.map((card, index) => (
          <Reveal key={card.label} index={index + 1} className="h-full">
            <StatCard
              label={card.label}
              value={card.value}
              prefix={card.prefix}
              suffix={card.suffix}
              decimals={card.decimals}
              tone={card.tone}
              hint={"hint" in card ? card.hint : undefined}
            />
          </Reveal>
        ))}
      </div>
    </div>
  );
}

function MonthlySection({ rows }: { rows: DividendsMonthlyRow[] }) {
  return (
    <div className="surface overflow-hidden">
      <div className="flex items-center justify-between px-4 py-3">
        <h2 className="text-base font-semibold">Monthly Dividends</h2>
        <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
          {rows.length} months
        </span>
      </div>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full min-w-[1160px] text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              <th className="px-3 py-2 font-medium">Month</th>
              <th className="px-3 py-2 text-right font-medium">Gross</th>
              <th className="px-3 py-2 text-right font-medium">Withholding</th>
              <th className="px-3 py-2 text-right font-medium">Cash Dividends</th>
              <th className="px-3 py-2 text-right font-medium">Scrip Dividends</th>
              <th className="px-3 py-2 text-right font-medium">Total Dividends</th>
              <th className="px-3 py-2 text-right font-medium">Dividend Count</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && (
              <tr>
                <td colSpan={7} className="px-3 py-6 text-center text-text-muted">
                  No dividends match the selected filters.
                </td>
              </tr>
            )}
            {rows.map((row) => (
              <tr key={row.month} className="border-b border-border/60 transition-colors last:border-0 hover:bg-bg-hover/40">
                <td className="px-3 py-2">{formatMonthLabel(row.month)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.gross_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_total_eur)}</td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getCashNet(row))}`}>{eur(getCashNet(row))}</td>
                <td className={`px-3 py-2 text-right font-mono ${
                  row.scrip_dividends_eur == null ? "text-text-muted" : signedColor(row.scrip_dividends_eur)
                }`} title={scripCoverageTitle(row)}>
                  <NullableAmount value={row.scrip_dividends_eur} />
                </td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getTotalNet(row))}`}>
                  <span className="inline-flex items-center justify-end gap-2">
                    {eur(getTotalNet(row))}
                    <PartialBadge coverage={row} />
                  </span>
                </td>
                <td className="px-3 py-2 text-right font-mono">{row.dividend_count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

type DividendsBySymbolKey = keyof Pick<
  DividendsBySymbolRow,
  "symbol" | "gross_eur" | "withholding_total_eur" | "net_eur" | "scrip_dividends_eur" | "total_net" | "dividend_count" | "yoc_pct"
>;

const BY_SYMBOL_COLS: { key: DividendsBySymbolKey; label: string; num?: boolean }[] = [
  { key: "symbol", label: "Symbol" },
  { key: "gross_eur", label: "Gross", num: true },
  { key: "withholding_total_eur", label: "Withholding", num: true },
  { key: "net_eur", label: "Cash Dividends", num: true },
  { key: "scrip_dividends_eur", label: "Scrip Dividends", num: true },
  { key: "total_net", label: "Total Dividends", num: true },
  { key: "dividend_count", label: "Dividend Count", num: true },
  { key: "yoc_pct", label: "Cash YoC", num: true },
];

function yocLabel(row: Pick<DividendsBySymbolRow, "yoc_pct" | "yoc_basis" | "yoc_dividend_frequency">) {
  if (row.yoc_basis === "insufficient_history") {
    return { text: "—", title: "Not enough dividend history to infer a cadence yet" };
  }
  if (row.yoc_pct == null) {
    return { text: "—", title: "No current holding / cost basis for this symbol" };
  }
  const freq = row.yoc_dividend_frequency;
  const freqLabel =
    freq === 12 ? "monthly" : freq === 4 ? "quarterly" : freq === 2 ? "semi-annual" : freq === 1 ? "annual" : null;
  return {
    text: `${row.yoc_pct.toFixed(2)}%`,
    title: freqLabel ? `Annualized on cost basis, inferred ${freqLabel} cadence` : "Annualized on cost basis",
  };
}

function BySymbolSection({ rows }: { rows: DividendsBySymbolRow[] }) {
  const [sortKey, setSortKey] = useState<DividendsBySymbolKey>("total_net");
  const [dir, setDir] = useState<"asc" | "desc">("desc");

  const sorted = useMemo(
    () =>
      [...rows].sort((a, b) => {
        const left = resolveDividendSortValue(a, sortKey);
        const right = resolveDividendSortValue(b, sortKey);
        const comparison = compareValues(left, right);
        return dir === "asc" ? comparison : -comparison;
      }),
    [dir, rows, sortKey],
  );

  function onSort(key: DividendsBySymbolKey) {
    if (key === sortKey) setDir((current) => (current === "asc" ? "desc" : "asc"));
    else {
      setSortKey(key);
      setDir(key === "symbol" ? "asc" : "desc");
    }
  }

  return (
    <div className="surface overflow-hidden">
      <div className="flex items-center justify-between px-4 py-3">
        <h2 className="text-base font-semibold">By Symbol</h2>
        <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
          {rows.length} symbols
        </span>
      </div>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full min-w-[1080px] text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              {BY_SYMBOL_COLS.map((column) => (
                <th
                  key={column.key}
                  onClick={() => onSort(column.key)}
                  className={`cursor-pointer select-none px-3 py-2 font-medium hover:text-text ${column.num ? "text-right" : ""}`}
                >
                  {column.label}
                  <span className="ml-1">{sortKey === column.key ? (dir === "asc" ? "▲" : "▼") : ""}</span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {sorted.length === 0 && (
              <tr>
                <td colSpan={8} className="px-3 py-6 text-center text-text-muted">
                  No symbol-level dividends available.
                </td>
              </tr>
            )}
            {sorted.map((row) => {
              const yoc = yocLabel(row);
              return (
              <tr key={row.symbol} className="border-b border-border/60 transition-colors last:border-0 hover:bg-bg-hover/40">
                <td className="px-3 py-2 font-semibold">{row.symbol}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.gross_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_total_eur)}</td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getCashNet(row))}`}>{eur(getCashNet(row))}</td>
                <td className={`px-3 py-2 text-right font-mono ${
                  row.scrip_dividends_eur == null ? "text-text-muted" : signedColor(row.scrip_dividends_eur)
                }`} title={scripCoverageTitle(row)}>
                  <NullableAmount value={row.scrip_dividends_eur} />
                </td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getTotalNet(row))}`}>
                  <span className="inline-flex items-center justify-end gap-2">
                    {eur(getTotalNet(row))}
                    <PartialBadge coverage={row} />
                  </span>
                </td>
                <td className="px-3 py-2 text-right font-mono">{row.dividend_count}</td>
                <td className="px-3 py-2 text-right font-mono text-text-muted" title={yoc.title}>
                  {yoc.text}
                </td>
              </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

type DividendsYearlyKey = keyof Pick<
  DividendsYearlyRow,
  "year" | "gross_eur" | "withholding_eur" | "net_eur" | "scrip_dividends_eur" | "total_net" | "dividend_count"
>;

const BY_YEAR_COLS: { key: DividendsYearlyKey; label: string; num?: boolean }[] = [
  { key: "year", label: "Year" },
  { key: "gross_eur", label: "Gross", num: true },
  { key: "withholding_eur", label: "Withholding", num: true },
  { key: "net_eur", label: "Cash Dividends", num: true },
  { key: "scrip_dividends_eur", label: "Scrip Dividends", num: true },
  { key: "total_net", label: "Total Dividends", num: true },
  { key: "dividend_count", label: "Dividend Count", num: true },
];

function ByYearSection({ rows }: { rows: DividendsYearlyRow[] }) {
  const [sortKey, setSortKey] = useState<DividendsYearlyKey>("year");
  const [dir, setDir] = useState<"asc" | "desc">("asc");

  const sorted = useMemo(
    () =>
      [...rows].sort((a, b) => {
        const left = resolveDividendSortValue(a, sortKey);
        const right = resolveDividendSortValue(b, sortKey);
        const comparison = compareValues(left, right);
        return dir === "asc" ? comparison : -comparison;
      }),
    [dir, rows, sortKey],
  );

  function onSort(key: DividendsYearlyKey) {
    if (key === sortKey) setDir((current) => (current === "asc" ? "desc" : "asc"));
    else {
      setSortKey(key);
      setDir(key === "year" ? "asc" : "desc");
    }
  }

  return (
    <div className="surface overflow-hidden">
      <div className="flex items-center justify-between px-4 py-3">
        <h2 className="text-base font-semibold">By Year</h2>
        <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
          {rows.length} years
        </span>
      </div>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full min-w-[980px] text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              {BY_YEAR_COLS.map((column) => (
                <th
                  key={column.key}
                  onClick={() => onSort(column.key)}
                  className={`cursor-pointer select-none px-3 py-2 font-medium hover:text-text ${column.num ? "text-right" : ""}`}
                >
                  {column.label}
                  <span className="ml-1">{sortKey === column.key ? (dir === "asc" ? "▲" : "▼") : ""}</span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {sorted.length === 0 && (
              <tr>
                <td colSpan={7} className="px-3 py-6 text-center text-text-muted">
                  No yearly dividend comparison data available.
                </td>
              </tr>
            )}
            {sorted.map((row) => (
              <tr key={row.year} className="border-b border-border/60 transition-colors last:border-0 hover:bg-bg-hover/40">
                <td className="px-3 py-2 font-semibold">{row.year}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.gross_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_eur)}</td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getCashNet(row))}`}>{eur(getCashNet(row))}</td>
                <td className={`px-3 py-2 text-right font-mono ${
                  row.scrip_dividends_eur == null ? "text-text-muted" : signedColor(row.scrip_dividends_eur)
                }`} title={scripCoverageTitle(row)}>
                  <NullableAmount value={row.scrip_dividends_eur} />
                </td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getTotalNet(row))}`}>
                  <span className="inline-flex items-center justify-end gap-2">
                    {eur(getTotalNet(row))}
                    <PartialBadge coverage={row} />
                  </span>
                </td>
                <td className="px-3 py-2 text-right font-mono">{row.dividend_count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="border-t border-border px-4 py-2 text-xs text-text-muted">{YEAR_MONTH_CAPTION}</p>
    </div>
  );
}

type YoyGrowthRow = {
  year: number;
  priorYear: number;
  monthsCompared: number;
  thisYearNet: number;
  priorYearNet: number;
  pctChange: number | null;
  isPartialYear: boolean;
  thisYearIsPartial: boolean;
  priorYearIsPartial: boolean;
  coverageTitle: string;
};

/** Number of fully-elapsed calendar months in `year` as of `now` (0-12). */
function completeMonthsForYear(year: number, now: Date): number {
  if (year > now.getFullYear()) return 0;
  if (year < now.getFullYear()) return 12;
  return now.getMonth(); // now.getMonth() is 0-indexed → equals count of complete months so far
}

function sumNetThroughMonth(rows: DividendsMonthlyRow[], year: number, monthLimit: number): number {
  return rows
    .filter((row) => {
      const { year: rowYear, month } = parseYearMonth(row.month);
      return rowYear === year && month <= monthLimit;
    })
    .reduce((total, row) => total + getTotalNet(row), 0);
}

function rowsThroughMonth(rows: DividendsMonthlyRow[], year: number, monthLimit: number) {
  return rows.filter((row) => {
    const { year: rowYear, month } = parseYearMonth(row.month);
    return rowYear === year && month <= monthLimit;
  });
}

/**
 * Builds year-over-year total dividend growth rows (most recent year first).
 * The current calendar year is necessarily partial, so every comparison uses
 * the same number of complete months on both sides (e.g. Jan-Aug this year
 * vs Jan-Aug last year) rather than comparing a partial year to a full one.
 */
function computeYoyGrowth(rows: DividendsMonthlyRow[]): YoyGrowthRow[] {
  const now = new Date();
  const years = Array.from(new Set(rows.map((row) => parseYearMonth(row.month).year))).sort((a, b) => b - a);
  const result: YoyGrowthRow[] = [];
  for (const year of years) {
    const priorYear = year - 1;
    if (!years.includes(priorYear)) continue;
    const monthsCompared = Math.min(completeMonthsForYear(year, now), completeMonthsForYear(priorYear, now));
    if (monthsCompared <= 0) continue;
    const thisYearRows = rowsThroughMonth(rows, year, monthsCompared);
    const priorYearRows = rowsThroughMonth(rows, priorYear, monthsCompared);
    const thisYearNet = sumNetThroughMonth(thisYearRows, year, monthsCompared);
    const priorYearNet = sumNetThroughMonth(priorYearRows, priorYear, monthsCompared);
    const thisYearIsPartial = thisYearRows.some((row) => row.total_dividends_is_partial);
    const priorYearIsPartial = priorYearRows.some((row) => row.total_dividends_is_partial);
    const pctChange =
      !thisYearIsPartial && !priorYearIsPartial && priorYearNet !== 0
        ? ((thisYearNet - priorYearNet) / Math.abs(priorYearNet)) * 100
        : null;
    const valued = [...thisYearRows, ...priorYearRows].reduce(
      (total, row) => total + row.scrip_events_valued,
      0,
    );
    const events = [...thisYearRows, ...priorYearRows].reduce(
      (total, row) => total + row.scrip_events_total,
      0,
    );
    result.push({
      year,
      priorYear,
      monthsCompared,
      thisYearNet,
      priorYearNet,
      pctChange,
      isPartialYear: monthsCompared < 12,
      thisYearIsPartial,
      priorYearIsPartial,
      coverageTitle: `${valued} of ${events} scrip events valued across both periods`,
    });
  }
  return result;
}

function YoyGrowthSection({ rows }: { rows: DividendsMonthlyRow[] }) {
  const growth = useMemo(() => computeYoyGrowth(rows), [rows]);

  return (
    <div className="surface overflow-hidden">
      <div className="flex items-center justify-between px-4 py-3">
        <h2 className="text-base font-semibold">Year-over-Year Growth</h2>
        <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
          {growth.length} comparisons
        </span>
      </div>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full min-w-[720px] text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              <th className="px-3 py-2 font-medium">Comparison</th>
              <th className="px-3 py-2 text-right font-medium">Months Compared</th>
              <th className="px-3 py-2 text-right font-medium">This Period Total</th>
              <th className="px-3 py-2 text-right font-medium">Prior Period Total</th>
              <th className="px-3 py-2 text-right font-medium">Change</th>
            </tr>
          </thead>
          <tbody>
            {growth.length === 0 && (
              <tr>
                <td colSpan={5} className="px-3 py-6 text-center text-text-muted">
                  Not enough multi-year history to compute growth yet.
                </td>
              </tr>
            )}
            {growth.map((row) => (
              <tr
                key={row.year}
                className="border-b border-border/60 transition-colors last:border-0 hover:bg-bg-hover/40"
              >
                <td className="px-3 py-2 font-semibold">
                  {row.year} vs {row.priorYear}
                  {row.isPartialYear && (
                    <span className="ml-2 rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-[10px] font-normal uppercase tracking-wide text-text-muted">
                      YTD
                    </span>
                  )}
                  {(row.thisYearIsPartial || row.priorYearIsPartial) && (
                    <span
                      className="ml-2 rounded-[var(--radius-pill)] border border-accent-orange/40 bg-accent-orange/10 px-2 py-0.5 text-[10px] font-normal uppercase tracking-wide text-accent-orange"
                      title={row.coverageTitle}
                    >
                      Partial
                    </span>
                  )}
                </td>
                <td className="px-3 py-2 text-right font-mono">
                  Jan–{MONTHS[row.monthsCompared - 1].label}
                </td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.thisYearNet)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.priorYearNet)}</td>
                <td className={`px-3 py-2 text-right font-mono ${row.pctChange === null ? "text-text-muted" : signedColor(row.pctChange)}`}>
                  {row.pctChange === null ? "—" : `${row.pctChange >= 0 ? "+" : ""}${row.pctChange.toFixed(1)}%`}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="border-t border-border px-4 py-2 text-xs text-text-muted">
        Each comparison uses the same number of complete months on both sides, so the current (partial) year is
        never compared against a full prior year.
      </p>
    </div>
  );
}

function MonthlyNetChart({ rows }: { rows: DividendsMonthlyRow[] }) {
  if (!rows.length) return <p className="text-sm text-text-muted">No data.</p>;
  const chartData = rows.map((row) => ({ label: formatMonthLabel(row.month), total_net: getTotalNet(row) }));

  return (
    <div style={{ height: 260 }}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={chartData} margin={{ top: 8, right: 8, bottom: 4, left: 2 }}>
          <CartesianGrid stroke="rgba(148,163,184,0.08)" strokeDasharray="3 3" vertical={false} />
          <XAxis
            dataKey="label"
            tick={{ fill: "#8d969e", fontSize: 10 }}
            tickLine={false}
            axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
            interval={0}
            angle={-30}
            textAnchor="end"
            height={48}
          />
          <YAxis
            tick={{ fill: "#8d969e", fontSize: 10 }}
            tickLine={false}
            axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
            tickFormatter={(value) => eur(Number(value))}
            width={72}
          />
          <ReferenceLine y={0} stroke="rgba(148,163,184,0.35)" />
          <Tooltip cursor={{ fill: "rgba(148,163,184,0.08)" }} content={<ChartTooltip />} />
          <Bar dataKey="total_net" name="Total Dividends" fill="#00c493" radius={[3, 3, 0, 0]} maxBarSize={28} isAnimationActive={false} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

function YearOverYearChart({ rows, selectedYears }: { rows: DividendsMonthlyRow[]; selectedYears: Set<number> }) {
  const years = Array.from(new Set(rows.map((row) => parseYearMonth(row.month).year))).sort((a, b) => a - b);
  const visibleYears = years.filter((year) => selectedYears.has(year));
  if (!years.length) return <p className="text-sm text-text-muted">No multi-year data.</p>;

  const byMonth = new Map<number, Record<string, number | string>>();
  for (let month = 1; month <= 12; month += 1) {
    byMonth.set(month, { monthLabel: MONTHS[month - 1].label });
  }
  for (const row of rows) {
    const { year, month } = parseYearMonth(row.month);
    const bucket = byMonth.get(month);
    if (bucket) bucket[String(year)] = getTotalNet(row);
  }
  const chartData = Array.from(byMonth.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([, value]) => value);

  return (
    <>
      <div style={{ height: 260 }}>
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={chartData} margin={{ top: 8, right: 8, bottom: 4, left: 2 }}>
            <CartesianGrid stroke="rgba(148,163,184,0.08)" strokeDasharray="3 3" vertical={false} />
            <XAxis
              dataKey="monthLabel"
              tick={{ fill: "#8d969e", fontSize: 10 }}
              tickLine={false}
              axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
            />
            <YAxis
              tick={{ fill: "#8d969e", fontSize: 10 }}
              tickLine={false}
              axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
              tickFormatter={(value) => eur(Number(value))}
              width={72}
            />
            <Tooltip content={<ChartTooltip />} />
            <Legend wrapperStyle={{ fontSize: 11, color: "#8d969e" }} iconType="circle" iconSize={8} />
            {visibleYears.map((year) => (
              <Line
                key={year}
                type="monotone"
                dataKey={String(year)}
                name={String(year)}
                stroke={LINE_COLORS[years.indexOf(year) % LINE_COLORS.length]}
                strokeWidth={2}
                dot={{ r: 2 }}
                connectNulls
                isAnimationActive={false}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-2 text-xs text-text-muted">{YEAR_MONTH_CAPTION}</p>
    </>
  );
}

function CumulativeChart({ rows }: { rows: DividendsCumulativeRow[] }) {
  if (!rows.length) return <p className="text-sm text-text-muted">No cumulative dividend history.</p>;
  const chartData = rows.map((row) => ({ month: formatMonthLabel(row.month), cumulative_total_net: getCumulativeTotalNet(row) }));

  return (
    <>
      <div style={{ height: 260 }}>
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={chartData} margin={{ top: 8, right: 8, bottom: 4, left: 2 }}>
            <XAxis
              dataKey="month"
              tick={{ fill: "#8d969e", fontSize: 10 }}
              tickLine={false}
              axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
              interval={0}
              angle={-30}
              textAnchor="end"
              height={48}
            />
            <YAxis
              tick={{ fill: "#8d969e", fontSize: 10 }}
              tickLine={false}
              axisLine={{ stroke: "rgba(148,163,184,0.15)" }}
              tickFormatter={(value) => eur(Number(value))}
              width={72}
            />
            <Tooltip content={<ChartTooltip />} />
            <Area
              type="monotone"
              dataKey="cumulative_total_net"
              name="Cumulative Total"
              stroke="#5b61ff"
              fill="rgba(91,97,255,0.25)"
              strokeWidth={2}
              isAnimationActive={false}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-2 text-xs text-text-muted">{YEAR_MONTH_CAPTION}</p>
    </>
  );
}

type DividendSortKey =
  | "trade_date"
  | "account_id"
  | "symbol"
  | "gross_eur"
  | "withholding_total_eur"
  | "net_eur";

const POSITION_COLS: {
  key:
    | DividendSortKey
    | "gross_amount"
    | "gross_currency"
    | "fees_eur"
    | "withholding_source_eur"
    | "withholding_destination_eur";
  label: string;
  num?: boolean;
  sortable?: boolean;
}[] = [
  { key: "trade_date", label: "Trade Date", sortable: true },
  { key: "account_id", label: "Account", sortable: true },
  { key: "symbol", label: "Symbol", sortable: true },
  { key: "gross_amount", label: "Gross Native", num: true },
  { key: "gross_currency", label: "Currency" },
  { key: "gross_eur", label: "Gross EUR", num: true, sortable: true },
  { key: "fees_eur", label: "Fees EUR", num: true },
  { key: "withholding_source_eur", label: "Withholding Src", num: true },
  { key: "withholding_destination_eur", label: "Withholding Dest", num: true },
  { key: "withholding_total_eur", label: "Withholding Total", num: true, sortable: true },
  { key: "net_eur", label: "Cash Net EUR", num: true, sortable: true },
];

function DividendsDetail({ rows, accounts }: { rows: DividendPosition[]; accounts: BrokerAccount[] }) {
  const [sortKey, setSortKey] = useState<DividendSortKey>("trade_date");
  const [dir, setDir] = useState<"asc" | "desc">("desc");

  const sorted = useMemo(
    () =>
      [...rows].sort((a, b) => {
        const left = resolveDividendSortValue(a, sortKey);
        const right = resolveDividendSortValue(b, sortKey);
        const comparison = compareValues(left, right);
        return dir === "asc" ? comparison : -comparison;
      }),
    [dir, rows, sortKey],
  );

  function onSort(key: DividendSortKey) {
    if (key === sortKey) setDir((current) => (current === "asc" ? "desc" : "asc"));
    else {
      setSortKey(key);
      setDir(key === "trade_date" ? "desc" : "asc");
    }
  }

  return (
    <details open className="surface overflow-hidden">
      <summary className="flex cursor-pointer items-center justify-between px-4 py-3">
        <span className="text-base font-semibold">Dividends Detail</span>
        <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
          {rows.length} rows
        </span>
      </summary>
      <div className="overflow-x-auto border-t border-border">
        <table className="w-full min-w-[1380px] text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              {POSITION_COLS.map((column) => (
                <th
                  key={column.key}
                  onClick={column.sortable ? () => onSort(column.key as DividendSortKey) : undefined}
                  className={`${column.sortable ? "cursor-pointer select-none hover:text-text" : ""} px-3 py-2 font-medium ${column.num ? "text-right" : ""}`}
                >
                  {column.label}
                  <span className="ml-1">
                    {column.sortable && sortKey === column.key ? (dir === "asc" ? "▲" : "▼") : ""}
                  </span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {sorted.length === 0 && (
              <tr>
                <td colSpan={POSITION_COLS.length} className="px-3 py-6 text-center text-text-muted">
                  No dividend movements match the selected filters.
                </td>
              </tr>
            )}
            {sorted.map((row) => (
              <tr key={row.id} className="border-b border-border/60 transition-colors last:border-0 hover:bg-bg-hover/40">
                <td className="px-3 py-2 font-mono">{row.trade_date}</td>
                <td className="px-3 py-2"><AccountBadge accountId={row.account_id || ""} accounts={accounts} /></td>
                <td className="px-3 py-2 font-semibold">{row.symbol}</td>
                <td className="px-3 py-2 text-right font-mono">{nativeCurrency(row.gross_amount, row.gross_currency)}</td>
                <td className="px-3 py-2 font-mono">{row.gross_currency}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.gross_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.fees_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_source_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_destination_eur)}</td>
                <td className="px-3 py-2 text-right font-mono">{eur(row.withholding_total_eur)}</td>
                <td className={`px-3 py-2 text-right font-mono ${signedColor(getCashNet(row))}`}>{eur(getCashNet(row))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

export default function DividendsView() {
  const [initialFilters] = useState(readInitialDividendFilters);
  const [year, setYear] = useState<string>(initialFilters.year);
  const [months, setMonths] = useState<string[]>(initialFilters.months);
  const [symbols, setSymbols] = useState<string[]>(initialFilters.symbols);
  const [accountIds, setAccountIds] = useState<string[]>(initialFilters.accountIds);
  const [data, setData] = useState<DividendsReport | null>(null);
  const [comparisonData, setComparisonData] = useState<DividendsReport | null>(null);
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [selectedYoyYears, setSelectedYoyYears] = useState<Set<number>>(new Set());
  const yoyNoneSelected = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    listAccounts()
      .then((resp) => setAccounts(resp.accounts))
      .catch(() => setAccounts([]));
  }, []);

  const fetchData = useCallback(async () => {
    setError(null);
    setLoading(true);

    const params = new URLSearchParams();
    if (year) params.set("year", year);
    if (months.length) params.set("month", months.join(","));
    if (symbols.length) params.set("symbol", symbols.join(","));
    if (accountIds.length) params.set("account_id", accountIds.join(","));

    const comparisonParams = new URLSearchParams();
    if (symbols.length) comparisonParams.set("symbol", symbols.join(","));
    if (accountIds.length) comparisonParams.set("account_id", accountIds.join(","));

    const qs = params.toString();
    const comparisonQs = comparisonParams.toString();
    window.history.replaceState({}, "", qs ? `/economics/dividends?${qs}` : "/economics/dividends");

    try {
      const [mainRes, comparisonRes] = await Promise.all([
        fetch(`/api/economics/dividends${qs ? `?${qs}` : ""}`),
        fetch(`/api/economics/dividends${comparisonQs ? `?${comparisonQs}` : ""}`),
      ]);
      const [mainBody, comparisonBody] = await Promise.all([
        mainRes.json().catch(() => ({})),
        comparisonRes.json().catch(() => ({})),
      ]);
      if (!mainRes.ok) throw new Error((mainBody as { error?: string }).error || `HTTP ${mainRes.status}`);
      if (!comparisonRes.ok) throw new Error((comparisonBody as { error?: string }).error || `HTTP ${comparisonRes.status}`);
      setData(mainBody as DividendsReport);
      setComparisonData(comparisonBody as DividendsReport);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load dividends data.");
    } finally {
      setLoading(false);
    }
  }, [accountIds, months, symbols, year]);

  useEffect(() => {
    const timeoutId = window.setTimeout(() => {
      void fetchData();
    }, 0);
    return () => window.clearTimeout(timeoutId);
  }, [fetchData]);

  const yearOptions = getYearOptions(data?.filters.years ?? [], year);
  const symbolOptions = (data?.filters.symbols ?? []).map((symbol) => ({ value: symbol, label: symbol }));
  const accountOptions = (data?.filters.account_ids ?? []).map((accountId) => ({
    value: accountId,
    label: getAccountName(accountId, accounts),
  }));
  const yoyRows = comparisonData?.monthly ?? EMPTY_MONTHLY_ROWS;
  const yearlyRows = comparisonData?.yearly ?? EMPTY_YEARLY_ROWS;
  const cumulativeRows = comparisonData?.cumulative ?? EMPTY_CUMULATIVE_ROWS;

  const availableYoyYears = useMemo(
    () => Array.from(new Set(yoyRows.map((row) => parseYearMonth(row.month).year))).sort((a, b) => a - b),
    [yoyRows],
  );

  useEffect(() => {
    const timeoutId = window.setTimeout(() => {
      setSelectedYoyYears((prev) => {
        if (yoyNoneSelected.current && prev.size === 0) return prev;
        const stillValid = prev.size > 0 && Array.from(prev).every((y) => availableYoyYears.includes(y));
        return stillValid ? prev : new Set(availableYoyYears);
      });
    }, 0);
    return () => window.clearTimeout(timeoutId);
  }, [availableYoyYears]);

  function toggleYoyYear(yearValue: number) {
    yoyNoneSelected.current = false;
    setSelectedYoyYears((prev) => {
      const next = new Set(prev);
      if (next.has(yearValue)) next.delete(yearValue);
      else next.add(yearValue);
      return next;
    });
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Economics · Dividends</h1>
        <p className="mt-1 text-sm text-text-muted">
          Gross, withholding, net income, and dividend snowball trends across your accounts and symbols.
        </p>
      </div>

      <EconomicsTabs />

      {error && (
        <div className="rounded-[var(--radius)] border border-accent-red/40 bg-accent-red/10 px-4 py-3 text-sm">
          ⚠️ {error}
        </div>
      )}

      {data && <SummaryRow summary={data.summary} monthly={data.monthly} />}

      <div className="surface p-4">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-semibold">Filters</h2>
          <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs text-text-muted">
            {data?.summary.total_dividends ?? 0} dividends
          </span>
        </div>
        <div className="flex flex-wrap items-end gap-4">
          <div className="flex flex-col gap-1">
            <span className="text-xs text-text-muted">Year</span>
            <select
              value={year}
              onChange={(event) => setYear(event.target.value)}
              className="rounded-[var(--radius)] border border-border bg-bg-input px-3 py-1.5 text-sm text-text"
            >
              <option value="">All Years</option>
              {yearOptions.map((option) => (
                <option key={option} value={String(option)}>
                  {option}
                </option>
              ))}
            </select>
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-xs text-text-muted">Months</span>
            <MultiSelect options={MONTHS} selected={months} onChange={setMonths} allLabel="All Months" />
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-xs text-text-muted">Symbols</span>
            <MultiSelect options={symbolOptions} selected={symbols} onChange={setSymbols} allLabel="All Symbols" />
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-xs text-text-muted">Account</span>
            <MultiSelect options={accountOptions} selected={accountIds} onChange={setAccountIds} allLabel="All Accounts" />
          </div>
        </div>
      </div>

      {loading && !data && (
        <div className="surface px-4 py-12 text-center text-text-muted">
          Loading dividends data…
        </div>
      )}

      {data && comparisonData && (
        <>
          <MonthlySection rows={data.monthly} />
          <BySymbolSection rows={data.by_symbol} />
          <ByYearSection rows={yearlyRows} />
          <YoyGrowthSection rows={yoyRows} />

          <div className="surface p-4">
            <h2 className="mb-4 text-base font-semibold">Charts</h2>
            <div className="grid gap-6 xl:grid-cols-2">
              <div>
                <h3 className="mb-2 text-sm font-medium text-text-muted">Monthly Total Dividends</h3>
                <MonthlyNetChart rows={data.monthly} />
              </div>
              <div>
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-sm font-medium text-text-muted">Year-over-Year Monthly Comparison</h3>
                  <div className="flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      aria-label="None — deselect all comparison years"
                      aria-pressed={selectedYoyYears.size === 0}
                      onClick={() => {
                        yoyNoneSelected.current = true;
                        setSelectedYoyYears(new Set());
                      }}
                      className={`rounded-[var(--radius-pill)] border px-2.5 py-0.5 text-xs transition-colors ${
                        selectedYoyYears.size === 0
                          ? "border-accent-blue/40 bg-accent-blue/15 text-accent-blue"
                          : "border-border bg-bg-input text-text-muted hover:text-text"
                      }`}
                    >
                      None
                    </button>
                    {availableYoyYears.map((yearValue) => (
                      <button
                        key={yearValue}
                        type="button"
                        aria-pressed={selectedYoyYears.has(yearValue)}
                        onClick={() => toggleYoyYear(yearValue)}
                        className={`rounded-[var(--radius-pill)] border px-2.5 py-0.5 text-xs transition-colors ${
                          selectedYoyYears.has(yearValue)
                            ? "border-accent-blue/40 bg-accent-blue/15 text-accent-blue"
                            : "border-border bg-bg-input text-text-muted hover:text-text"
                        }`}
                      >
                        {yearValue}
                      </button>
                    ))}
                  </div>
                </div>
                <YearOverYearChart rows={yoyRows} selectedYears={selectedYoyYears} />
              </div>
              <div>
                <h3 className="mb-2 text-sm font-medium text-text-muted">Cumulative Total Dividends (Snowball)</h3>
                <CumulativeChart rows={cumulativeRows} />
              </div>
            </div>
          </div>

          <DividendsDetail rows={data.positions} accounts={accounts} />
        </>
      )}
    </div>
  );
}
