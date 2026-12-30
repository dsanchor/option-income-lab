import type { ActivityDoc, TechnicalEvidence } from "@/types/activity-detail";

function number(value: number | null | undefined, digits = 2): string {
  return typeof value === "number" && Number.isFinite(value)
    ? value.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits })
    : "Unavailable";
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1 rounded-[var(--radius)] border border-border bg-bg-input p-3 text-sm">
      <h3 className="font-semibold">{title}</h3>
      {children}
    </div>
  );
}

function EvidenceCards({ evidence: e }: { evidence: TechnicalEvidence }) {
  const b = e.bollinger;
  const l = e.levels;
  const p = l?.classic_pivots;
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      <Card title="Trend">
        <p>Close {number(e.price)} · SMA 20 {number(e.sma20)}</p>
        <p>SMA 50 {number(e.sma50)} · SMA 200 {number(e.sma200)}</p>
        <p>ADX {number(e.adx)} · +DI {number(e.plus_di)} · −DI {number(e.minus_di)}</p>
      </Card>
      <Card title="Momentum">
        <p>RSI {number(e.rsi)} · previous {number(e.rsi_previous)}</p>
        <p>MACD {number(e.macd, 4)} · signal {number(e.macd_signal, 4)}</p>
        <p>Previous MACD {number(e.macd_previous, 4)} · signal {number(e.macd_signal_previous, 4)}</p>
      </Card>
      <Card title="Bollinger Bands (20, 2)">
        <p>Upper {number(b?.upper)} · Mid {number(b?.mid)}</p>
        <p>Lower {number(b?.lower)} · Position {b?.position == null ? "Unavailable" : `${number(b.position * 100)}%`}</p>
      </Card>
      <Card title="Volume">
        <p>Latest {number(e.volume?.current, 0)}</p>
        <p>Prior 20-bar average {number(e.volume?.prior_20_mean, 0)}</p>
        <p>Relative volume {e.volume?.ratio == null ? "Unavailable" : `${number(e.volume.ratio)}×`}</p>
      </Card>
      <Card title="Support and resistance">
        <p>Prior 20-bar low {number(l?.support_20)} · high {number(l?.resistance_20)}</p>
        <p>Classic pivots ({p?.reference_bar_date ?? "unavailable"}):</p>
        <p>S1 {number(p?.s1)} · S2 {number(p?.s2)} · S3 {number(p?.s3)}</p>
        <p>R1 {number(p?.r1)} · R2 {number(p?.r2)} · R3 {number(p?.r3)}</p>
      </Card>
      <Card title="Possible divergences">
        <p>RSI: {e.divergences?.rsi?.replaceAll("_", " ") ?? "Unavailable"}</p>
        <p>MACD: {e.divergences?.macd?.replaceAll("_", " ") ?? "Unavailable"}</p>
        <p className="text-xs text-text-muted">Heuristic: last two confirmed five-bar close pivots in 60 sessions; not a reversal guarantee.</p>
      </Card>
    </div>
  );
}

export default function TechnicalEvidencePanel({ activity }: { activity: ActivityDoc }) {
  if (!("technical_evidence" in activity)) return null;
  const evidence = activity.technical_evidence;
  return (
    <section className="space-y-3 rounded-[var(--radius)] border border-border bg-bg-card p-4">
      <h2 className="text-lg font-semibold">Technical analysis</h2>
      <p className="whitespace-pre-wrap text-sm text-text">
        {activity.technical_analysis || "Technical commentary was not provided by the agent."}
      </p>
      {evidence ? (
        <>
          <p className="text-xs text-text-muted">
            {evidence.source} · Daily bar {evidence.bar_date ?? "unavailable"} · Latest bar status unknown (may be provisional or stale) · Calculated {evidence.calculated_at}
          </p>
          <EvidenceCards evidence={evidence} />
        </>
      ) : <p className="text-sm text-text-muted">Technical evidence was unavailable for this analysis.</p>}
    </section>
  );
}
