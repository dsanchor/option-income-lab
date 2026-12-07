import { nativeToEur, validFxContext } from "@/lib/cashDividendFx";
import type { ManualMovementRequest } from "@/types/portfolio";

export interface StockFxContext {
  currency: string;
  trade_date: string;
}

interface StockFxState extends StockFxContext {
  trade_value: string;
  fees: string;
  fx_rate: string;
}

export function updateStockMovementFx<T extends StockFxState>(
  previous: T,
  patch: Partial<T>,
  expectedContext?: StockFxContext,
): T {
  if (expectedContext && (expectedContext.currency !== previous.currency || expectedContext.trade_date !== previous.trade_date)) {
    return previous;
  }
  const next = { ...previous, ...patch };
  if (next.currency !== previous.currency || next.trade_date !== previous.trade_date) {
    next.fx_rate = "";
  }
  return next;
}

/** Preview and submission share the same six-place EUR conversions. Net remains server-derived. */
export function stockMovementMoney(form: StockFxState): Pick<ManualMovementRequest, "gross" | "fees" | "fx"> {
  const currency = form.currency || "EUR";
  const rate = currency === "EUR" ? "1" : form.fx_rate;
  if (currency !== "EUR" && (!validFxContext(currency, form.trade_date) || !nativeToEur("1", rate))) {
    throw new Error("Fetch a valid trade-date FX rate before saving a non-EUR movement.");
  }
  const grossEur = nativeToEur(form.trade_value, rate);
  const fees = form.fees || "0";
  const feesEur = nativeToEur(fees, rate);
  if (!grossEur || !feesEur) {
    throw new Error("Trade value and fees must be non-negative decimal amounts.");
  }
  return {
    gross: { amount: form.trade_value, currency, eur_amount: currency === "EUR" ? form.trade_value : grossEur },
    fees: { total: fees, currency, total_eur: currency === "EUR" ? fees : feesEur },
    fx: { rate, rate_source: "ECB" },
  };
}
