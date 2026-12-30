import type { ActivityDoc, TechnicalEvidence } from "@/types/activity-detail";

function number(value: number | null | undefined, digits = 2): string {
  return typeof value === "number" && Number.isFinite(value)
    ? value.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits })
    : "Unavailable";
}

type Tone = "positive" | "negative" | "caution" | "near" | "neutral";
type SignalValue = { label: string; tone: Tone };

const TONE_CLASSES: Record<Tone, string> = {
  positive: "border-accent-green/40 bg-accent-green/10 text-accent-green",
  negative: "border-accent-red/40 bg-accent-red/10 text-accent-red",
  caution: "border-accent-orange/40 bg-accent-orange/10 text-accent-orange",
  near: "border-yellow-400/40 bg-yellow-400/10 text-yellow-400",
  neutral: "border-border bg-bg-card text-text-muted",
};

function isNumber(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function Signal({ signal }: { signal: SignalValue }) {
  return (
    <span data-tone={signal.tone} className={`inline-flex rounded border px-2 py-0.5 text-xs font-medium ${TONE_CLASSES[signal.tone]}`}>
      {signal.label}
    </span>
  );
}

function direction(value: number | null | undefined, reference: number | null | undefined, label: string): SignalValue {
  if (!isNumber(value) || !isNumber(reference)) return { label: `${label}: unavailable`, tone: "neutral" };
  if (value > reference) return { label: `${label}: above`, tone: "positive" };
  if (value < reference) return { label: `${label}: below`, tone: "negative" };
  return { label: `${label}: equal`, tone: "neutral" };
}

function rsiSignal(current: number | null | undefined, previous: number | null | undefined): SignalValue {
  if (!isNumber(current) || current < 0 || current > 100) return { label: "RSI: unavailable", tone: "neutral" };
  if (current >= 70) return { label: "RSI: overbought (≥70)", tone: "caution" };
  if (current <= 30) return { label: "RSI: oversold (≤30)", tone: "caution" };
  if (!isNumber(previous) || previous < 0 || previous > 100) return { label: "RSI: mid-range", tone: "neutral" };
  if (current > previous) return { label: "RSI: rising vs previous bar", tone: "positive" };
  if (current < previous) return { label: "RSI: falling vs previous bar", tone: "negative" };
  return { label: "RSI: unchanged", tone: "neutral" };
}

function bollingerSignal(position: number | null | undefined): SignalValue {
  if (!isNumber(position)) return { label: "Band position: unavailable", tone: "neutral" };
  if (position <= 0) return { label: "At or below lower band", tone: "caution" };
  if (position >= 1) return { label: "At or above upper band", tone: "caution" };
  if (position <= 0.1) return { label: "Near lower band (within 10% of width)", tone: "near" };
  if (position >= 0.9) return { label: "Near upper band (within 10% of width)", tone: "near" };
  return { label: "Inside bands", tone: "neutral" };
}

function volumeSignal(ratio: number | null | undefined): SignalValue {
  if (!isNumber(ratio) || ratio < 0) return { label: "Relative volume: unavailable", tone: "neutral" };
  if (ratio >= 1.5) return { label: "Elevated volume (≥1.5× average)", tone: "near" };
  if (ratio <= 0.5) return { label: "Low volume (≤0.5× average)", tone: "neutral" };
  return { label: "Volume: 0.5×–1.5× average", tone: "neutral" };
}

function levelSignal(price: number | null | undefined, level: number | null | undefined, kind: "Support" | "Resistance"): SignalValue {
  if (!isNumber(price) || price <= 0 || !isNumber(level) || level <= 0) {
    return { label: `${kind}: unavailable`, tone: "neutral" };
  }
  const distance = (price - level) / level;
  if (kind === "Support" && distance < 0) return { label: "Close below support", tone: "negative" };
  if (kind === "Resistance" && distance > 0) return { label: "Close above resistance", tone: "positive" };
  if (Math.abs(distance) <= 0.02) return { label: `${kind}: within 2%`, tone: "near" };
  return { label: `${kind}: not breached`, tone: kind === "Support" ? "positive" : "neutral" };
}

function divergenceSignal(name: string, value: string | null | undefined): SignalValue {
  if (value === "bullish") return { label: `${name}: bullish`, tone: "positive" };
  if (value === "bearish") return { label: `${name}: bearish`, tone: "negative" };
  if (value === "bullish, bearish") return { label: `${name}: mixed`, tone: "caution" };
  if (value === "none_detected") return { label: `${name}: none detected`, tone: "neutral" };
  return { label: `${name}: unavailable`, tone: "neutral" };
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1 rounded-[var(--radius)] border border-border bg-bg-input p-3 text-sm">
      <h3 className="font-semibold">{title}</h3>
      {children}
    </div>
  );
}

function EvidenceCards({ evidence: e, agentType }: { evidence: TechnicalEvidence; agentType?: string }) {
  const b = e.bollinger;
  const l = e.levels;
  const p = l?.classic_pivots;
  const callUpside = ["covered_call", "open_call_monitor"].includes(agentType ?? "")
    && isNumber(e.price) && isNumber(l?.resistance_20) && l.resistance_20 > 0 && e.price > l.resistance_20;
  const putDownside = ["cash_secured_put", "open_put_monitor"].includes(agentType ?? "")
    && isNumber(e.price) && isNumber(l?.support_20) && l.support_20 > 0 && e.price < l.support_20;
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      <Card title="Trend">
        <Signal signal={direction(e.price, e.sma20, "Close vs SMA 20")} />
        <p>Close {number(e.price)} · SMA 20 {number(e.sma20)}</p>
        <p>SMA 50 {number(e.sma50)} · SMA 200 {number(e.sma200)}</p>
        <p>ADX {number(e.adx)} · +DI {number(e.plus_di)} · −DI {number(e.minus_di)}</p>
      </Card>
      <Card title="Momentum">
        <div className="flex flex-wrap gap-1">
          <Signal signal={rsiSignal(e.rsi, e.rsi_previous)} />
          <Signal signal={direction(e.macd, e.macd_signal, "MACD vs signal")} />
        </div>
        <p>RSI {number(e.rsi)} · previous {number(e.rsi_previous)}</p>
        <p>MACD {number(e.macd, 4)} · signal {number(e.macd_signal, 4)}</p>
        <p>Previous MACD {number(e.macd_previous, 4)} · signal {number(e.macd_signal_previous, 4)}</p>
      </Card>
      <Card title="Bollinger Bands (20, 2)">
        <Signal signal={bollingerSignal(b?.position)} />
        <p>Upper {number(b?.upper)} · Mid {number(b?.mid)}</p>
        <p>Lower {number(b?.lower)} · Position {b?.position == null ? "Unavailable" : `${number(b.position * 100)}%`}</p>
      </Card>
      <Card title="Volume">
        <Signal signal={volumeSignal(e.volume?.ratio)} />
        <p>Latest {number(e.volume?.current, 0)}</p>
        <p>Prior 20-bar average {number(e.volume?.prior_20_mean, 0)}</p>
        <p>Relative volume {e.volume?.ratio == null ? "Unavailable" : `${number(e.volume.ratio)}×`}</p>
      </Card>
      <Card title="Support and resistance">
        <div className="flex flex-wrap gap-1">
          <Signal signal={levelSignal(e.price, l?.support_20, "Support")} />
          <Signal signal={levelSignal(e.price, l?.resistance_20, "Resistance")} />
          {callUpside && <Signal signal={{ label: "Upside break may increase call assignment risk", tone: "caution" }} />}
          {putDownside && <Signal signal={{ label: "Downside break may increase put assignment risk", tone: "caution" }} />}
        </div>
        <p>Prior 20-bar low {number(l?.support_20)} · high {number(l?.resistance_20)}</p>
        <p>Classic pivots ({p?.reference_bar_date ?? "unavailable"}):</p>
        <p>S1 {number(p?.s1)} · S2 {number(p?.s2)} · S3 {number(p?.s3)}</p>
        <p>R1 {number(p?.r1)} · R2 {number(p?.r2)} · R3 {number(p?.r3)}</p>
      </Card>
      <Card title="Possible divergences">
        <div className="flex flex-wrap gap-1">
          <Signal signal={divergenceSignal("RSI", e.divergences?.rsi)} />
          <Signal signal={divergenceSignal("MACD", e.divergences?.macd)} />
        </div>
        <p className="text-xs text-text-muted">Heuristic: last two confirmed five-bar close pivots in 60 sessions; not a reversal guarantee.</p>
      </Card>
    </div>
  );
}

export default function TechnicalEvidencePanel({ activity, agentType }: { activity: ActivityDoc; agentType?: string }) {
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
          <p className="text-xs text-text-muted">
            Green/red describe bullish/bearish underlying signals, not position profit or a prediction; orange/yellow flag extremes or proximity, and gray means neutral or unavailable. For short calls, upside can increase assignment risk; for short puts, downside can increase it.
          </p>
          <EvidenceCards evidence={evidence} agentType={agentType ?? activity.agent_type} />
        </>
      ) : <p className="text-sm text-text-muted">Technical evidence was unavailable for this analysis.</p>}
    </section>
  );
}
