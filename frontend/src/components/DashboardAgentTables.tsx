"use client";

import { useState } from "react";
import Link from "next/link";
import MonitoringHistoryDialog from "@/components/MonitoringHistoryDialog";
import AccessibleDialog from "@/components/AccessibleDialog";
import { useRouter } from "next/navigation";
import { timeAgo } from "@/lib/format";
import {
  activityStyle,
  moneynessStyle,
  riskStyle,
  styleFor,
} from "@/lib/badges";
import TriggerButton from "@/components/TriggerButton";
import type { AgentTable, AgentRow, RecentActivityRef } from "@/types/dashboard";

function Badge({
  style,
  children,
  title,
}: {
  style: { color: string; bg: string; border: string };
  children: React.ReactNode;
  title?: string;
}) {
  return (
    <span
      title={title}
      className="inline-flex items-center rounded-[var(--radius-pill)] border px-2 py-0.5 text-xs font-medium"
      style={{ color: style.color, background: style.bg, borderColor: style.border }}
    >
      {children}
    </span>
  );
}

function money(n?: number | null): string {
  return n != null ? `$${n.toFixed(2)}` : "—";
}

function GapCell({ row }: { row: AgentRow }) {
  if (row.paused || row.strike_pct == null) return <>—</>;
  const isCall = row.option_type === "call";
  const positive = row.strike_pct > 0;
  // For calls, above strike (positive) is bad (red); for puts it is good (green).
  const color =
    (isCall && positive) || (!isCall && !positive)
      ? "var(--accent-red)"
      : "var(--accent-green)";
  return <span style={{ color }}>{`${positive ? "+" : ""}${row.strike_pct.toFixed(1)}%`}</span>;
}

function RecentCell({
  items,
  paused,
  recommendationSource
}: {
  items?: RecentActivityRef[];
  paused?: boolean;
  recommendationSource?: "agent" | "alpha" | null;
}) {
  if (paused || !items || items.length === 0) return <>—</>;

  // When recommendation_source is "alpha", display SELL + ALPHA badges
  const isAlphaRec = recommendationSource === "alpha";

  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {isAlphaRec ? (
        <span className="inline-flex items-center gap-1">
          <Link
            href={`/activities/${items[0]?.id}`}
            onClick={(e) => e.stopPropagation()}
            title={items[0]?.reason || items[0]?.timestamp?.slice(0, 16)}
          >
            <Badge style={activityStyle("SELL")}>SELL</Badge>
          </Link>
          <Badge style={styleFor("purple")}>ALPHA</Badge>
        </span>
      ) : (
        items.map((act, i) => (
          <span
            key={act.id || `${act.timestamp || "activity"}-${i}`}
            className="inline-flex items-center gap-1"
          >
            <Link
              href={`/activities/${act.id}`}
              onClick={(e) => e.stopPropagation()}
              title={act.reason || act.timestamp?.slice(0, 16)}
            >
              <Badge style={activityStyle(act.activity)}>{act.activity || "N/A"}</Badge>
            </Link>
          </span>
        ))
      )}
    </span>
  );
}

function DpsCell({
  row,
  onWarningClick,
}: {
  row: AgentRow;
  onWarningClick?: (row: AgentRow) => void;
}) {
  if (row.dps_score == null) return <>—</>;
  const color =
    row.dps_score >= 70
      ? "var(--accent-green)"
      : row.dps_score >= 50
        ? "var(--accent-orange)"
        : "var(--accent-red)";
  const delta = (v: number | null | undefined, title: string) =>
    v == null ? null : (
      <span
        title={title}
        style={{
          color: v > 0 ? "var(--accent-green)" : v < 0 ? "var(--accent-red)" : "var(--text-muted)",
        }}
      >
        {v > 0 ? `+${v}` : v}
      </span>
    );
  // Cross detected: green while DPS avg >=50; below 50 yellow if the gap is
  // narrowing, red if widening.
  const trend = row.dps_gap_distance_trend;
  const dpsAvg = row.dps_score_smoothed ?? row.dps_score;
  const crossed = row.dps_gap_cross_detected ?? row.dps_gap_warning;
  const trendText = trend ? ` — distance ${trend}` : "";
  const gapSignal = !crossed
    ? null
    : dpsAvg != null && dpsAvg >= 50
      ? {
          color: "var(--accent-green)",
          title: `Gap%/DPS(avg) lines have crossed, DPS avg >=50${trendText}`,
        }
      : trend === "widening"
        ? {
            color: "var(--accent-red)",
            title: `Gap%/DPS(avg) lines have crossed, DPS avg <50 and distance widening`,
          }
        : {
            color: "var(--accent-yellow, #f5c518)",
            title: `Gap%/DPS(avg) lines have crossed, DPS avg <50${trendText}`,
          };
  const clickable = !!onWarningClick && !!row.position_id;
  const Wrapper = clickable ? "button" : "span";
  return (
    <Wrapper
      className={`whitespace-nowrap ${clickable ? "cursor-pointer rounded px-1 text-right hover:bg-bg-hover" : ""}`}
      {...(clickable
        ? {
            type: "button" as const,
            title: "Click for monitoring history",
            onClick: (e: React.MouseEvent) => {
              e.stopPropagation();
              onWarningClick!(row);
            },
          }
        : {})}
    >
      <strong style={{ color }}>{row.dps_score}</strong>
      {row.dps_score_smoothed != null && (
        <span
          className="ml-1 text-[0.72rem] text-text-muted"
          title="DPS smoothed (3-session average)"
        >
          (avg {row.dps_score_smoothed})
        </span>
      )}
      <span className="ml-1 text-[0.72rem] text-text-muted">
        {delta(row.dps_delta_1d, "1-day change")}
      </span>
      {gapSignal && (
        <span
          className="ml-1 text-[0.95rem] leading-none"
          style={{ color: gapSignal.color }}
          title={gapSignal.title}
        >
          {"\u26A0\uFE0E"}
        </span>
      )}
    </Wrapper>
  );
}

const TH = "px-3 py-2 text-left text-xs font-semibold uppercase tracking-wide text-text-muted";
const THNUM = `${TH} text-right`;
const TD = "px-3 py-2 text-sm align-middle";
const TDNUM = `${TD} text-right font-mono`;

export default function DashboardAgentTables({ tables }: { tables: AgentTable[] }) {
  const router = useRouter();
  const [historyRow, setHistoryRow] = useState<AgentRow | null>(null);
  const [pulseRow, setPulseRow] = useState<AgentRow | null>(null);

  return (
    <div className="space-y-5">
      {pulseRow && (
        <AccessibleDialog titleId="pulse-dialog-title" onClose={() => setPulseRow(null)}>
          <div className="flex items-center justify-between gap-4">
            <h2 id="pulse-dialog-title" className="text-lg font-semibold">Pulse · {pulseRow.display}</h2>
            <button type="button" onClick={() => setPulseRow(null)} aria-label="Close pulse details">✕</button>
          </div>
          <p className="mt-2 text-sm text-text-muted">Informational comparison with the latest monitoring activity; not a trade recommendation.</p>
          <p className="mt-2 text-sm">State: {pulseRow.pulse?.state || "unavailable"}</p>
          {(pulseRow.pulse?.activity_id || pulseRow.recent_activities?.[0]?.id) ? (
            <p className="mt-3 text-sm">Baseline: <Link className="text-accent-blue underline" href={`/activities/${encodeURIComponent(pulseRow.pulse?.activity_id || pulseRow.recent_activities?.[0]?.id || "")}`}>original activity</Link> · {pulseRow.pulse?.baseline_at || pulseRow.recent_activities?.[0]?.timestamp}</p>
          ) : <p className="mt-3 text-sm">No valid current baseline or fresh comparison is available.</p>}
          <dl className="mt-3 space-y-3 text-sm">
            {(["price", "delta", "pnl_pct"] as const).map((metric) => {
              const component = pulseRow.pulse?.components[metric];
              return (
                <div key={metric}>
                  <dt className="font-semibold">{metric === "price" ? "Price / gap" : metric === "delta" ? "Delta" : "P&L (mark estimate)"}</dt>
                  <dd>{component ? (
                    <>Baseline {component.baseline.toFixed(2)} → now {component.now.toFixed(2)}; change {component.change >= 0 ? "+" : ""}{component.change.toFixed(2)}{metric === "price" ? " gap percentage points" : metric === "pnl_pct" ? " percentage points" : " absolute delta"} · observed {component.as_of}
                      {metric === "price" && Number.isFinite(Number(pulseRow.strike)) && Number(pulseRow.strike) > 0 && <> · gap {((component.baseline - Number(pulseRow.strike)) / Number(pulseRow.strike) * 100).toFixed(2)}% → {((component.now - Number(pulseRow.strike)) / Number(pulseRow.strike) * 100).toFixed(2)}%</>}
                      {metric === "pnl_pct" && component.ask != null && <> · buy-to-close ask {component.ask.toFixed(2)} (not the mark)</>}
                      <span className="mt-1 block text-text-muted">
                        {component.direction > 0 ? "Improved" : component.direction < 0 ? "Deteriorated" : "No significant change"}
                        {metric === "price" ? `: ${pulseRow.option_type === "call" ? "a lower underlying price reduces short CALL moneyness risk" : "a higher underlying price reduces short PUT moneyness risk"}.` : metric === "delta" ? ": lower absolute delta reduces directional exposure." : ": a higher estimated captured premium improves the mark result."}
                      </span>
                    </>
                  ) : "Unavailable or stale"}</dd>
                </div>
              );
            })}
          </dl>
          <p className="mt-4 text-xs text-text-muted">Deadbands: gap 0.25, 0.75, 1.5 percentage points; absolute delta 0.025, 0.075, 0.15; P&amp;L 2, 5, 10 percentage points. Conflicting meaningful moves are mixed. Evidence older than 20 minutes is unavailable.</p>
        </AccessibleDialog>
      )}
      {historyRow?.position_id && (
        <MonitoringHistoryDialog
          symbol={historyRow.symbol}
          positionId={historyRow.position_id}
          title={historyRow.display}
          onClose={() => setHistoryRow(null)}
        />
      )}
      {tables.map((agent) => {
        const isPM = agent.is_position_monitor;
        const isBuy = agent.key === "buy_tracker";
        const globallyDisabled = agent.enabled === false;
        const deactivatedId = `agent-${agent.key}-deactivated`;
        return (
          <section
            key={agent.key}
            aria-label={`${agent.label}${globallyDisabled ? " — deactivated globally" : ""}`}
            data-deactivated={globallyDisabled || undefined}
            className={`surface overflow-hidden ${
              globallyDisabled ? "border-text-muted/40 bg-bg-input/30" : ""
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 px-4 py-3">
              <h2 className="flex items-center gap-2 text-base font-semibold">
                {agent.label}
                {globallyDisabled ? (
                  <span
                    id={deactivatedId}
                    role="status"
                    aria-label={`${agent.label} deactivated globally`}
                    className="rounded-[var(--radius-pill)] border border-text-muted/40 bg-bg-input px-2 py-0.5 text-xs font-medium text-text-muted"
                  >
                    Deactivated globally
                  </span>
                ) : agent.last_update_ts ? (
                  <span className="rounded-[var(--radius-pill)] bg-bg-input px-2 py-0.5 text-xs font-normal text-text-muted">
                    last update {timeAgo(agent.last_update_ts)}
                  </span>
                ) : null}
              </h2>
              <TriggerButton agent={agent.key} globallyDisabled={globallyDisabled} />
            </div>

            {agent.rows.length === 0 ? (
              <p
                aria-describedby={globallyDisabled ? deactivatedId : undefined}
                className={`px-4 py-8 text-center text-sm text-text-muted ${
                  globallyDisabled ? "opacity-60" : ""
                }`}
              >
                No alerts recorded yet
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[640px] border-collapse">
                  <thead>
                    <tr className="border-b border-border/70">
                      <th className={TH}>{isPM ? "Position" : "Symbol"}</th>
                      <th className={THNUM}>Price</th>
                      {!isBuy && <th className={THNUM}>Gap</th>}
                      {isPM && <th className={TH}>Pulse</th>}
                      <th className={TH}>Recent</th>
                      {isPM ? (
                        <>
                          <th className={THNUM}>DTE</th>
                          <th className={TH}>Moneyness</th>
                          <th className={TH}>Risk</th>
                          <th className={THNUM}>Delta</th>
                          <th className={THNUM}>P&amp;L</th>
                          <th className={THNUM}>DPS</th>
                        </>
                      ) : isBuy ? (
                        <>
                          <th className={TH}>Entry Zone</th>
                          <th className={TH}>Triggers</th>
                        </>
                      ) : (
                        <>
                          <th className={THNUM}>Strike</th>
                          <th className={TH}>Expiry</th>
                          <th className={THNUM}>Premium</th>
                        </>
                      )}
                      <th className={TH} />
                    </tr>
                  </thead>
                  <tbody>
                    {agent.rows.map((row) => {
                      const lastActivityId = row.recent_activities?.[0]?.id;
                      return (
                      <tr
                        key={row.key}
                        data-position-id={row.position_id || undefined}
                        aria-disabled={globallyDisabled}
                        aria-describedby={globallyDisabled ? deactivatedId : undefined}
                        onClick={() =>
                          lastActivityId
                            ? router.push(`/activities/${lastActivityId}`)
                            : router.push(`/symbols/${row.symbol}`)
                        }
                        className={`cursor-pointer border-b border-border/40 transition-colors hover:bg-bg-hover ${
                          row.paused || globallyDisabled ? "opacity-50" : ""
                        } ${
                          globallyDisabled ? "bg-bg-input/30" : ""
                        }`}
                      >
                        <td className={TD}>
                          <strong>{row.display}</strong>
                          {row.paused && (
                            <span className="ml-2 rounded-[var(--radius-pill)] bg-bg-input px-1.5 py-0.5 text-xs text-text-muted">
                              ⏸ {row.paused_until}
                            </span>
                          )}
                        </td>
                        <td className={TDNUM} title={isPM ? (row.pulse?.components.price ? `Pulse quote observed ${row.pulse.components.price.as_of}` : "Last available price; no fresh pulse quote") : undefined}>
                          {row.paused ? "—" : money(row.underlying_price)}
                        </td>
                        {!isBuy && (
                          <td className={TDNUM} title={isPM ? (row.pulse?.components.price ? `Gap from pulse quote observed ${row.pulse.components.price.as_of}` : "Last available gap; no fresh pulse quote") : undefined}>
                            <GapCell row={row} />
                          </td>
                        )}
                        {isPM && (
                          <td className={TD}>
                            <button
                              type="button"
                              aria-label={`Pulse details for ${row.display}: ${row.pulse?.state || "unavailable"}`}
                              title={`Compared with the last monitoring activity: ${row.pulse?.state || "unavailable"}. Click for evidence and quote timestamps.`}
                              className={`inline-flex min-h-8 min-w-8 items-center justify-center whitespace-nowrap rounded px-1 font-mono text-xs font-semibold hover:bg-bg-hover ${row.pulse?.state === "improving" ? "text-accent-green" : row.pulse?.state === "deteriorating" ? "text-accent-red" : "text-text-muted"}`}
                              onClick={(event) => { event.stopPropagation(); setPulseRow(row); }}
                            >
                              {row.pulse?.state === "improving" ? "▲".repeat(Math.max(1, Math.min(3, row.pulse.level))) : row.pulse?.state === "deteriorating" ? "▼".repeat(Math.max(1, Math.min(3, row.pulse.level))) : row.pulse?.state === "mixed" ? "↔" : row.pulse?.state === "unchanged" ? "=" : "—"}
                            </button>
                          </td>
                        )}
                        <td className={TD}>
                          <RecentCell
                            items={row.recent_activities}
                            paused={row.paused}
                            recommendationSource={row.recommendation_source}
                          />
                        </td>
                        {isPM ? (
                          <>
                            <td className={TDNUM}>{row.dte ?? "—"}</td>
                            <td className={TD}>
                              {row.moneyness ? (
                                <Badge style={moneynessStyle(row.moneyness)}>{row.moneyness}</Badge>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className={TD}>
                              {row.assignment_risk ? (
                                <Badge
                                  style={riskStyle(row.assignment_risk)}
                                  title={(row.risk_flags || []).join(", ")}
                                >
                                  {row.assignment_risk}
                                </Badge>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className={TDNUM} title={row.pulse?.components.delta ? `Pulse delta observed ${row.pulse.components.delta.as_of}` : "Last available delta; no fresh pulse delta"}>{row.delta != null ? row.delta.toFixed(2) : "—"}</td>
                            <td className={TDNUM} title={row.pulse?.components.pnl_pct ? `Pulse mark estimate observed ${row.pulse.components.pnl_pct.as_of}` : "Last available P&L; no fresh pulse option quote"}>
                              {row.pnl_pct != null ? (
                                <span
                                  style={{
                                    color: row.pnl_pct >= 0 ? "var(--accent-green)" : "var(--accent-red)",
                                  }}
                                >
                                  {row.pnl_pct >= 0 ? "+" : ""}
                                  {row.pnl_pct.toFixed(1)}%
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className={TDNUM}>
                              <DpsCell row={row} onWarningClick={setHistoryRow} />
                            </td>
                          </>
                        ) : isBuy ? (
                          <>
                            <td className={TD}>{row.paused ? "—" : row.entry_zone || "—"}</td>
                            <td className={TD}>
                              <span className="inline-flex flex-wrap gap-1">
                                {!row.paused &&
                                  (row.technical_triggers || []).slice(0, 3).map((t, i) => (
                                    <Badge key={i} style={styleFor("cyan")}>
                                      {t}
                                    </Badge>
                                  ))}
                              </span>
                            </td>
                          </>
                        ) : (
                          <>
                            <td className={TDNUM}>{row.paused ? "—" : row.strike ?? "—"}</td>
                            <td className={TD}>{row.paused ? "—" : row.expiration || "—"}</td>
                            <td className={TDNUM}>{row.paused ? "—" : money(row.premium)}</td>
                          </>
                        )}
                        <td className={TD}>
                          <TriggerButton
                            agent={agent.key}
                            symbol={row.symbol}
                            position={
                              row.position_id
                                ? {
                                    position_id: row.position_id,
                                    option_type: row.option_type,
                                    strike: row.strike,
                                    expiration: row.expiration,
                                    account_id: row.account_id,
                                    contract_id: row.contract_id,
                                    instrument_id: row.instrument_id,
                                    is_paper: row.is_paper,
                                  }
                                : undefined
                            }
                            compact
                            globallyDisabled={globallyDisabled}
                          />
                        </td>
                      </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
