"use client";

import { useEffect, useState, useCallback, useRef } from "react";
import { X, RefreshCw } from "lucide-react";
import { createMovement, createTransfer, getFxRate, listAccounts, listSecurities } from "@/lib/portfolio-api";
import type {
  BrokerAccount,
  ManualMovementRequest,
  MovementWarning,
  OptionContractType,
  OptionLinkKind,
  OptionTxnType,
  TransferRequest,
} from "@/types/portfolio";
import { OPTION_TXN_TYPES } from "@/types/portfolio";
import type { SecurityMaster } from "@/types/portfolio";
import CorporateActionForm from "@/components/CorporateActionForm";
import OptionPositionLinkPicker from "@/components/OptionPositionLinkPicker";
import { formatAccountName } from "@/lib/accountDisplay";
import { nativeToEur, validFxContext } from "@/lib/cashDividendFx";
import { stockMovementMoney, updateStockMovementFx } from "@/lib/stockMovementFx";
import type { StockFxContext } from "@/lib/stockMovementFx";

const inputCls =
  "w-full rounded-[var(--radius)] border border-border bg-bg-input px-3 py-2 text-sm text-text placeholder:text-text-muted focus:border-accent-blue focus:outline-none";
const labelCls = "mb-1 block text-xs font-medium text-text-muted";

/** UI-only type selector — Transfer is NOT a TxnType enum but a separate endpoint. */
type UiMovementType = "BUY" | "SELL" | "DIVIDEND" | "TRANSFER" | OptionTxnType;

const TXN_TYPES: Array<{ value: UiMovementType; label: string; description: string }> = [
  { value: "BUY", label: "Buy", description: "Purchase shares or other securities" },
  { value: "SELL", label: "Sell", description: "Sell shares" },
  { value: "DIVIDEND", label: "Dividend / Corp. Action", description: "Cash or scrip dividend" },
  { value: "CALL_SELL", label: "Call Sell", description: "Covered-call opening premium received" },
  { value: "CALL_BUY", label: "Call Buy", description: "Call buyback paid to close" },
  { value: "PUT_SELL", label: "Put Sell", description: "Cash-secured-put premium received" },
  { value: "PUT_BUY", label: "Put Buy", description: "Put buyback paid to close" },
  { value: "TRANSFER", label: "Transfer", description: "Move shares between accounts" },
];

const OPTION_LINK_KIND_BY_TXN_TYPE: Record<OptionTxnType, Extract<OptionLinkKind, "OPEN_SELL" | "CLOSE_BUY">> = {
  CALL_SELL: "OPEN_SELL",
  CALL_BUY: "CLOSE_BUY",
  PUT_SELL: "OPEN_SELL",
  PUT_BUY: "CLOSE_BUY",
};

const OPTION_TYPE_BY_TXN_TYPE: Record<OptionTxnType, OptionContractType> = {
  CALL_SELL: "call",
  CALL_BUY: "call",
  PUT_SELL: "put",
  PUT_BUY: "put",
};

// ─── FX Helper ────────────────────────────────────────────────────────────────

interface FxHelperProps {
  currency: string;
  date: string;
  rate: string;
  onRate: (rate: string) => void;
}

function FxHelper({ currency, date, rate, onRate }: FxHelperProps) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestId = useRef(0);

  // The helper is keyed by currency/date; obsolete requests cannot update the new context.
  useEffect(() => () => { requestId.current += 1; }, []);

  const fetch = useCallback(async () => {
    if (!validFxContext(currency, date)) return;
    const id = ++requestId.current;
    setLoading(true);
    setError(null);
    try {
      const result = await getFxRate(currency, "EUR", date);
      if (id !== requestId.current) return;
      if (result.from_currency !== currency || result.to_currency !== "EUR" ||
          !validFxContext(currency, result.date) || result.date > date ||
          !nativeToEur("1", result.rate)) {
        throw new Error("Invalid FX observation");
      }
      onRate(result.rate);
    } catch {
      if (id !== requestId.current) return;
      onRate("");
      setError("FX rate unavailable");
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [currency, date, onRate]);

  if (!currency || currency === "EUR") return null;

  return (
    <div className="flex items-center gap-2 text-xs text-text-muted">
      {rate ? (
        <span className="text-accent-green">
          1 {currency} = {rate} EUR
          {" "}
          <button type="button" onClick={fetch} disabled={loading} className="underline hover:text-text disabled:opacity-40" title="Refresh FX rate">
            <RefreshCw size={10} className="inline" />
          </button>
        </span>
      ) : (
        <button
          type="button"
          onClick={fetch}
          disabled={loading || !validFxContext(currency, date)}
          className="underline hover:text-text disabled:opacity-40"
        >
          {loading ? "Fetching rate…" : `Get ${currency}/EUR rate`}
        </button>
      )}
      {error && <span className="text-accent-red">{error}</span>}
    </div>
  );
}

function StockEurSummary({ form, txnType }: { form: BuyFormState | SellFormState; txnType: "BUY" | "SELL" }) {
  if (form.currency === "EUR") return null;
  let money;
  try {
    money = stockMovementMoney(form);
  } catch {
    return <p className="sm:col-span-2 text-xs text-text-muted">Fetch a valid FX rate to calculate EUR amounts.</p>;
  }
  const gross = Number(money.gross.eur_amount);
  const fees = Number(money.fees?.total_eur ?? "0");
  const net = txnType === "BUY" ? gross + fees : gross - fees;
  const qty = Number(form.quantity);
  const rows: Array<[string, number]> = [
    ["Gross EUR (before fees)", gross],
    ["Fees EUR", fees],
    [txnType === "BUY" ? "Net EUR (total cost)" : "Net EUR (after fees)", net],
  ];
  if (qty > 0) rows.push([txnType === "BUY" ? "All-in cost per share EUR" : "Net per share EUR", net / qty]);
  return (
    <div className="sm:col-span-2 rounded-[var(--radius)] border border-border bg-bg-hover/50 px-3 py-2 text-xs text-text-muted space-y-1">
      {rows.map(([label, amount]) => (
        <div key={label} className="flex justify-between">
          <span>{label}</span>
          <span className="font-mono text-text">EUR {amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 })}</span>
        </div>
      ))}
    </div>
  );
}

// ─── Account Select Helper ────────────────────────────────────────────────────

function AccountSelect({
  value,
  onChange,
  accounts,
  label,
  required = false,
  placeholder = "Sin asignar",
}: {
  value: string;
  onChange: (v: string) => void;
  accounts: BrokerAccount[];
  label: string;
  required?: boolean;
  placeholder?: string;
}) {
  return (
    <div>
      <label className={labelCls}>{label}{required ? " *" : ""}</label>
      <select value={value} onChange={(e) => onChange(e.target.value)} className={inputCls} required={required}>
        <option value="_unassigned">{placeholder}</option>
        {accounts.map((a) => (
          <option key={a.account_id} value={a.account_id}>{formatAccountName(a)}</option>
        ))}
      </select>
    </div>
  );
}

// ─── Security Select Helper ────────────────────────────────────────────────────

function SecuritySelect({
  value,
  onChange,
  securities,
}: {
  value: string;
  onChange: (v: string) => void;
  securities: SecurityMaster[];
}) {
  return (
    <div>
      <label className={labelCls}>Symbol *</label>
      <select value={value} onChange={(e) => onChange(e.target.value)} className={inputCls} required>
        <option value="">— Select symbol —</option>
        {securities.map((s) => (
          <option key={s.security_id} value={s.security_id}>
            {s.ticker} — {s.company_name}
          </option>
        ))}
      </select>
    </div>
  );
}

// ─── OPTION Form ─────────────────────────────────────────────────────────────

interface OptionFormState {
  security_id: string;
  account_id: string;
  trade_date: string;
  gross_amount_usd: string;
  gross_eur_amount: string;
  commission_eur: string;
  option_position_id: string;
  option_strike: string;
  option_expiration: string;
  option_symbol: string;
  option_close_date: string;
  notes: string;
}

interface OptionFormProps {
  txnType: OptionTxnType;
  form: OptionFormState;
  onChange: (f: Partial<OptionFormState>) => void;
  accounts: BrokerAccount[];
  securities: SecurityMaster[];
}

function OptionForm({ txnType, form, onChange, accounts, securities }: OptionFormProps) {
  const optionType = OPTION_TYPE_BY_TXN_TYPE[txnType];
  const optionLinkKind = OPTION_LINK_KIND_BY_TXN_TYPE[txnType];
  const grossEur = parseFloat(form.gross_eur_amount) || 0;
  const commissionEur = parseFloat(form.commission_eur) || 0;
  const isOpeningSell = optionLinkKind === "OPEN_SELL";
  const netPreview = grossEur > 0 || commissionEur > 0
    ? isOpeningSell
      ? grossEur - commissionEur
      : grossEur + commissionEur
    : null;

  return (
    <div className="space-y-4">
      <div className="rounded-[var(--radius)] border border-accent-purple/20 bg-accent-purple/5 px-3 py-2 text-xs text-text-muted">
        ℹ Option movements are <strong className="text-text">inventory-neutral</strong>: quantity is fixed at{" "}
        <strong className="text-text">0</strong> and the backend derives net from gross and commission.
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div className="sm:col-span-2">
          <SecuritySelect
            value={form.security_id}
            onChange={(v) => onChange({ security_id: v })}
            securities={securities}
          />
        </div>
        <AccountSelect
          value={form.account_id}
          onChange={(v) => onChange({ account_id: v })}
          accounts={accounts}
          label="Account"
        />
        <div>
          <label className={labelCls}>Trade date *</label>
          <input
            type="date"
            value={form.trade_date}
            onChange={(e) => onChange({ trade_date: e.target.value })}
            className={inputCls}
            required
          />
        </div>
        <div>
          <label className={labelCls}>Option type</label>
          <input
            type="text"
            value={optionType}
            className={`${inputCls} bg-bg-hover text-text-muted`}
            disabled
            aria-readonly="true"
          />
          <div className="mt-1 text-xs text-text-muted">Auto-set from the selected movement type.</div>
        </div>
        <div>
          <label className={labelCls}>Link kind</label>
          <input
            type="text"
            value={optionLinkKind}
            className={`${inputCls} bg-bg-hover text-text-muted`}
            disabled
            aria-readonly="true"
          />
          <div className="mt-1 text-xs text-text-muted">Opening sells use OPEN_SELL; buybacks use CLOSE_BUY.</div>
        </div>
        <OptionPositionLinkPicker
          symbol={securities.find((s) => s.security_id === form.security_id)?.ticker ?? null}
          txnType={txnType}
          value={form.option_position_id}
          onChange={(positionId) => onChange({ option_position_id: positionId })}
        />
        <div>
          <label className={labelCls}>Strike</label>
          <input
            type="number"
            step="any"
            min="0"
            value={form.option_strike}
            onChange={(e) => onChange({ option_strike: e.target.value })}
            placeholder="0.00"
            className={inputCls}
          />
        </div>
        <div>
          <label className={labelCls}>Expiration</label>
          <input
            type="date"
            value={form.option_expiration}
            onChange={(e) => onChange({ option_expiration: e.target.value })}
            className={inputCls}
          />
        </div>
        <div>
          <label className={labelCls}>Option symbol</label>
          <input
            type="text"
            value={form.option_symbol}
            onChange={(e) => onChange({ option_symbol: e.target.value })}
            placeholder="Broker contract label (optional)"
            className={inputCls}
          />
        </div>
        <div>
          <label className={labelCls}>Close date</label>
          <input
            type="date"
            value={form.option_close_date}
            onChange={(e) => onChange({ option_close_date: e.target.value })}
            className={inputCls}
          />
          <div className="mt-1 text-xs text-text-muted">Usually added later once the position is closed.</div>
        </div>
      </div>

      <div className="rounded-[var(--radius)] border border-border bg-bg-card/40 p-3">
        <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-text-muted">Cash flow</div>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div>
            <label className={labelCls}>Gross USD *</label>
            <input
              type="number"
              step="any"
              min="0"
              value={form.gross_amount_usd}
              onChange={(e) => onChange({ gross_amount_usd: e.target.value })}
              placeholder="0.00"
              className={inputCls}
              required
            />
          </div>
          <div>
            <label className={labelCls}>Gross EUR *</label>
            <input
              type="number"
              step="any"
              min="0"
              value={form.gross_eur_amount}
              onChange={(e) => onChange({ gross_eur_amount: e.target.value })}
              placeholder="0.00"
              className={inputCls}
              required
            />
          </div>
          <div>
            <label className={labelCls}>Commission EUR *</label>
            <input
              type="number"
              step="any"
              min="0"
              value={form.commission_eur}
              onChange={(e) => onChange({ commission_eur: e.target.value })}
              placeholder="0.00"
              className={inputCls}
              required
            />
          </div>
        </div>
        {netPreview !== null && (
          <div className="mt-3 rounded-[var(--radius)] border border-border bg-bg-hover/50 px-3 py-2 text-xs text-text-muted">
            <span className="font-medium text-text">Estimated net EUR:</span>{" "}
            <span className="font-mono text-text">
              €{netPreview.toLocaleString("es-ES", { minimumFractionDigits: 2, maximumFractionDigits: 6 })}
            </span>
            <span className="ml-2">
              {isOpeningSell ? "(gross − commission)" : "(gross + commission)"} — server recomputes on save.
            </span>
          </div>
        )}
      </div>

      <div>
        <label className={labelCls}>Notes</label>
        <textarea
          value={form.notes}
          onChange={(e) => onChange({ notes: e.target.value })}
          rows={2}
          className={`${inputCls} resize-none`}
        />
      </div>
    </div>
  );
}

// ─── BUY Form ─────────────────────────────────────────────────────────────────

interface BuyFormProps {
  form: BuyFormState;
  onChange: (f: Partial<BuyFormState>, expectedContext?: StockFxContext) => void;
  accounts: BrokerAccount[];
  securities: SecurityMaster[];
}

interface BuyFormState {
  security_id: string;
  account_id: string;
  trade_date: string;
  quantity: string;
  price_per_share: string;
  trade_value: string;   // net consideration (price × qty, excluding fees)
  currency: string;
  fx_rate: string;
  fees: string;
  notes: string;
}

function BuyForm({ form, onChange, accounts, securities }: BuyFormProps) {
  // Amendment G: live computation
  const qty = parseFloat(form.quantity) || 0;
  const price = parseFloat(form.price_per_share) || 0;
  const tradeVal = parseFloat(form.trade_value) || 0;
  const fees = parseFloat(form.fees) || 0;

  const computedTV = qty > 0 && price > 0 ? qty * price : null;
  const mismatch =
    computedTV !== null && tradeVal > 0 && Math.abs(computedTV - tradeVal) > 0.01;
  const totalCostAllIn = tradeVal > 0 ? tradeVal + fees : null;
  const costPerShare = qty > 0 && totalCostAllIn != null ? totalCostAllIn / qty : null;

  function handleQtyChange(val: string) {
    const q = parseFloat(val) || 0;
    const p = parseFloat(form.price_per_share) || 0;
    if (q > 0 && p > 0 && form.trade_value === "") {
      onChange({ quantity: val, trade_value: (q * p).toFixed(4) });
    } else {
      onChange({ quantity: val });
    }
  }

  function handlePriceChange(val: string) {
    const q = parseFloat(form.quantity) || 0;
    const p = parseFloat(val) || 0;
    if (q > 0 && p > 0 && form.trade_value === "") {
      onChange({ price_per_share: val, trade_value: (q * p).toFixed(4) });
    } else {
      onChange({ price_per_share: val });
    }
  }

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
      <div className="sm:col-span-2">
        <SecuritySelect value={form.security_id} onChange={(v) => onChange({ security_id: v })} securities={securities} />
      </div>
      <AccountSelect value={form.account_id} onChange={(v) => onChange({ account_id: v })} accounts={accounts} label="Account" />
      <div>
        <label className={labelCls}>Trade date *</label>
        <input type="date" value={form.trade_date} onChange={(e) => onChange({ trade_date: e.target.value })} className={inputCls} required />
      </div>
      <div>
        <label className={labelCls}>Quantity *</label>
        <input type="number" step="any" min="0" value={form.quantity} onChange={(e) => handleQtyChange(e.target.value)} placeholder="Shares" className={inputCls} required />
      </div>
      <div>
        <label className={labelCls}>Price per share (without fees)</label>
        <input type="number" step="any" min="0" value={form.price_per_share} onChange={(e) => handlePriceChange(e.target.value)} placeholder="0.00 (optional)" className={inputCls} />
      </div>
      <div>
        <label className={labelCls}>Trade value (net consideration) *</label>
        <input type="number" step="any" min="0" value={form.trade_value} onChange={(e) => onChange({ trade_value: e.target.value })} placeholder="0.00" className={inputCls} required />
        {mismatch && (
          <p className="mt-1 text-xs text-accent-orange">
            ⚠ Qty × price ({computedTV?.toFixed(2)}) differs from trade value ({tradeVal.toFixed(2)}) by more than €0.01.
          </p>
        )}
      </div>
      <div>
        <label className={labelCls}>Currency</label>
        <input type="text" value={form.currency} onChange={(e) => onChange({ currency: e.target.value.toUpperCase() })} maxLength={3} placeholder="EUR" className={inputCls} />
      </div>
      <FxHelper key={`${form.currency}:${form.trade_date}`} currency={form.currency} date={form.trade_date} rate={form.fx_rate} onRate={(fx_rate) => onChange({ fx_rate }, form)} />
      <div>
        <label className={labelCls}>Fees</label>
        <input type="number" step="any" min="0" value={form.fees} onChange={(e) => onChange({ fees: e.target.value })} placeholder="0.00" className={inputCls} />
      </div>
      {/* Computed summary */}
      {totalCostAllIn != null && (
        <div className="sm:col-span-2 rounded-[var(--radius)] border border-border bg-bg-hover/50 px-3 py-2 text-xs text-text-muted space-y-1">
          <div className="flex justify-between">
            <span>Total cost (trade + fees)</span>
            <span className="font-mono font-medium text-text">
              {form.currency} {totalCostAllIn.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}
            </span>
          </div>
          {costPerShare != null && (
            <div className="flex justify-between">
              <span>All-in cost per share</span>
              <span className="font-mono text-text">
                {form.currency} {costPerShare.toLocaleString("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 6 })}
              </span>
            </div>
          )}
          <StockEurSummary form={form} txnType="BUY" />
        </div>
      )}
      <div className="sm:col-span-2">
        <label className={labelCls}>Notes</label>
        <textarea value={form.notes} onChange={(e) => onChange({ notes: e.target.value })} rows={2} className={`${inputCls} resize-none`} />
      </div>
    </div>
  );
}

// ─── SELL Form ────────────────────────────────────────────────────────────────

interface SellFormState {
  security_id: string;
  account_id: string;
  trade_date: string;
  quantity: string;
  price_per_share: string;
  trade_value: string;   // gross proceeds (before fees); was total_proceeds
  currency: string;
  fx_rate: string;
  fees: string;
  notes: string;
}

interface SellFormProps {
  form: SellFormState;
  onChange: (f: Partial<SellFormState>, expectedContext?: StockFxContext) => void;
  accounts: BrokerAccount[];
  securities: SecurityMaster[];
}

function SellForm({ form, onChange, accounts, securities }: SellFormProps) {
  // Amendment G: live computed net proceeds preview
  const tradeVal = parseFloat(form.trade_value) || 0;
  const fees = parseFloat(form.fees) || 0;
  const qty = parseFloat(form.quantity) || 0;
  const netProceeds = tradeVal > 0 ? tradeVal - fees : null;
  const proceedsPerShare = qty > 0 && netProceeds != null ? netProceeds / qty : null;

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div className="sm:col-span-2">
          <SecuritySelect value={form.security_id} onChange={(v) => onChange({ security_id: v })} securities={securities} />
        </div>
        <AccountSelect value={form.account_id} onChange={(v) => onChange({ account_id: v })} accounts={accounts} label="Account" />
        <div>
          <label className={labelCls}>Trade date *</label>
          <input type="date" value={form.trade_date} onChange={(e) => onChange({ trade_date: e.target.value })} className={inputCls} required />
        </div>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label className={labelCls}>Quantity *</label>
          <input
            type="number"
            step="any"
            min="0"
            value={form.quantity}
            onChange={(e) => onChange({ quantity: e.target.value })}
            placeholder="Shares"
            className={inputCls}
            required
          />
        </div>
        <div>
          <label className={labelCls}>Price per share (without fees)</label>
          <input type="number" step="any" min="0" value={form.price_per_share} onChange={(e) => onChange({ price_per_share: e.target.value })} placeholder="0.00 (optional)" className={inputCls} />
        </div>
        <div>
          <label className={labelCls}>Trade value (gross proceeds) *</label>
          <input type="number" step="any" min="0" value={form.trade_value} onChange={(e) => onChange({ trade_value: e.target.value })} placeholder="0.00" className={inputCls} required />
        </div>
        <div>
          <label className={labelCls}>Currency</label>
          <input type="text" value={form.currency} onChange={(e) => onChange({ currency: e.target.value.toUpperCase() })} maxLength={3} placeholder="EUR" className={inputCls} />
        </div>
        <FxHelper key={`${form.currency}:${form.trade_date}`} currency={form.currency} date={form.trade_date} rate={form.fx_rate} onRate={(fx_rate) => onChange({ fx_rate }, form)} />
        <div>
          <label className={labelCls}>Fees</label>
          <input type="number" step="any" min="0" value={form.fees} onChange={(e) => onChange({ fees: e.target.value })} placeholder="0.00" className={inputCls} />
        </div>
        {/* Computed net proceeds preview */}
        {netProceeds != null && (
          <div className="sm:col-span-2 rounded-[var(--radius)] border border-border bg-bg-hover/50 px-3 py-2 text-xs text-text-muted space-y-1">
            <div className="flex justify-between">
              <span>Net proceeds (after fees)</span>
              <span className="font-mono font-medium text-text">
                {form.currency} {netProceeds.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}
              </span>
            </div>
            {proceedsPerShare != null && (
              <div className="flex justify-between">
                <span>Net per share</span>
                <span className="font-mono text-text">
                  {form.currency} {proceedsPerShare.toLocaleString("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 6 })}
                </span>
              </div>
            )}
            <StockEurSummary form={form} txnType="SELL" />
          </div>
        )}
        <div className="sm:col-span-2">
          <label className={labelCls}>Notes</label>
          <textarea value={form.notes} onChange={(e) => onChange({ notes: e.target.value })} rows={2} className={`${inputCls} resize-none`} />
        </div>
      </div>
    </div>
  );
}

// ─── TRANSFER Form ────────────────────────────────────────────────────────────

interface TransferFormState {
  security_id: string;
  source_account_id: string;
  dest_account_id: string;
  trade_date: string;
  quantity: string;
  carried_cost_basis: string;
  transfer_fees: string;
  notes: string;
}

interface TransferFormProps {
  form: TransferFormState;
  onChange: (f: Partial<TransferFormState>) => void;
  accounts: BrokerAccount[];
  securities: SecurityMaster[];
}

function TransferForm({ form, onChange, accounts, securities }: TransferFormProps) {
  const sameAccount = form.source_account_id && form.dest_account_id && form.source_account_id === form.dest_account_id;

  return (
    <div className="space-y-3">
      <div className="rounded-[var(--radius)] border border-accent-blue/20 bg-accent-blue/5 px-3 py-2 text-xs text-text-muted">
        ℹ Transfer moves shares between your accounts. The <strong className="text-text">carried cost basis</strong> is automatically derived from the source account&apos;s holdings (editable). Transfer fees are recorded separately and do not change the cost basis.
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div className="sm:col-span-2">
          <SecuritySelect value={form.security_id} onChange={(v) => onChange({ security_id: v })} securities={securities} />
        </div>
        <AccountSelect
          value={form.source_account_id}
          onChange={(v) => onChange({ source_account_id: v })}
          accounts={accounts}
          label="Source account *"
          required
          placeholder="Sin asignar"
        />
        <AccountSelect
          value={form.dest_account_id}
          onChange={(v) => onChange({ dest_account_id: v })}
          accounts={accounts}
          label="Destination account *"
          required
          placeholder="Sin asignar"
        />
        {sameAccount && (
          <div className="sm:col-span-2 rounded-[var(--radius)] border border-accent-red/40 bg-accent-red/10 px-3 py-2 text-xs text-accent-red">
            Source and destination accounts cannot be the same.
          </div>
        )}
        <div>
          <label className={labelCls}>Transfer date *</label>
          <input type="date" value={form.trade_date} onChange={(e) => onChange({ trade_date: e.target.value })} className={inputCls} required />
        </div>
        <div>
          <label className={labelCls}>Quantity *</label>
          <input type="number" step="any" min="0" value={form.quantity} onChange={(e) => onChange({ quantity: e.target.value })} placeholder="Shares" className={inputCls} required />
        </div>
        <div>
          <label className={labelCls}>Carried cost basis (€, auto-derived)</label>
          <input type="number" step="any" min="0" value={form.carried_cost_basis} onChange={(e) => onChange({ carried_cost_basis: e.target.value })} placeholder="Auto-derived from source" className={inputCls} />
          <div className="mt-1 text-xs text-text-muted">Leave blank to derive automatically from source account holdings.</div>
        </div>
        <div>
          <label className={labelCls}>Transfer fees (€)</label>
          <input type="number" step="any" min="0" value={form.transfer_fees} onChange={(e) => onChange({ transfer_fees: e.target.value })} placeholder="0.00 (stored separately)" className={inputCls} />
          <div className="mt-1 text-xs text-text-muted">Stored separately; does not affect acquisition cost basis.</div>
        </div>
        <div className="sm:col-span-2">
          <label className={labelCls}>Notes</label>
          <textarea value={form.notes} onChange={(e) => onChange({ notes: e.target.value })} rows={2} className={`${inputCls} resize-none`} />
        </div>
      </div>
    </div>
  );
}

// ─── Main AddMovementDialog ───────────────────────────────────────────────────

export interface AddMovementDialogProps {
  onClose: () => void;
  onCreated: () => void;
}

export default function AddMovementDialog({ onClose, onCreated }: AddMovementDialogProps) {
  const [txnType, setTxnType] = useState<UiMovementType>("BUY");
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [securities, setSecurities] = useState<SecurityMaster[]>([]);
  const [loadingResources, setLoadingResources] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState(false);
  const [warnings, setWarnings] = useState<MovementWarning[]>([]);

  // Form states (BUY / SELL / TRANSFER — DIVIDEND handled by CorporateActionForm)
  const [buyForm, setBuyForm] = useState<BuyFormState>({
    security_id: "", account_id: "_unassigned", trade_date: "", quantity: "",
    price_per_share: "", trade_value: "", currency: "EUR", fx_rate: "", fees: "", notes: "",
  });
  const [sellForm, setSellForm] = useState<SellFormState>({
    security_id: "", account_id: "_unassigned", trade_date: "", quantity: "",
    price_per_share: "", trade_value: "", currency: "EUR", fx_rate: "", fees: "", notes: "",
  });
  const [transferForm, setTransferForm] = useState<TransferFormState>({
    security_id: "", source_account_id: "_unassigned", dest_account_id: "_unassigned",
    trade_date: "", quantity: "", carried_cost_basis: "", transfer_fees: "", notes: "",
  });
  const [optionForm, setOptionForm] = useState<OptionFormState>({
    security_id: "",
    account_id: "_unassigned",
    trade_date: "",
    gross_amount_usd: "",
    gross_eur_amount: "",
    commission_eur: "0",
    option_position_id: "",
    option_strike: "",
    option_expiration: "",
    option_symbol: "",
    option_close_date: "",
    notes: "",
  });

  const loadResources = useCallback(async () => {
    try {
      const [acctResp, secResp] = await Promise.allSettled([listAccounts(), listSecurities()]);
      if (acctResp.status === "fulfilled") setAccounts(acctResp.value.accounts);
      if (secResp.status === "fulfilled") setSecurities(secResp.value.securities);
    } finally {
      setLoadingResources(false);
    }
  }, []);

  useEffect(() => { loadResources(); }, [loadResources]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) { if (e.key === "Escape") onClose(); }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  const isOptionTxnType = OPTION_TXN_TYPES.includes(txnType as OptionTxnType);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setWarnings([]);

    try {
      // Helper to build AmountInput — eur_amount = amount when currency is already EUR
      function makeGross(amount: string, curr: string, eurAmount?: string) {
        return {
          amount,
          currency: curr,
          eur_amount: eurAmount || (curr === "EUR" ? amount : "0"),
        };
      }

      function makeFeesInput(total: string, curr: string) {
        return {
          total,
          currency: curr,
          total_eur: curr === "EUR" ? total : "0",
        };
      }

      if (txnType === "BUY") {
        if (!buyForm.security_id || !buyForm.trade_date || !buyForm.quantity || !buyForm.trade_value) {
          setError("Symbol, date, quantity, and trade value are required.");
          return;
        }
        const req: ManualMovementRequest = {
          txn_type: "BUY",
          security_id: buyForm.security_id,
          account_id: buyForm.account_id || "_unassigned",
          trade_date: buyForm.trade_date,
          quantity: buyForm.quantity,
          // gross = trade consideration (price × qty); server derives net = gross + fees.
          ...stockMovementMoney(buyForm),
          notes: buyForm.notes || undefined,
        };
        const movement = await createMovement(req);
        setWarnings(movement.warnings ?? []);

      } else if (txnType === "SELL") {
        if (!sellForm.security_id || !sellForm.trade_date || !sellForm.quantity || !sellForm.trade_value) {
          setError("Symbol, date, quantity, and trade value are required.");
          return;
        }
        const req: ManualMovementRequest = {
          txn_type: "SELL",
          security_id: sellForm.security_id,
          account_id: sellForm.account_id || "_unassigned",
          trade_date: sellForm.trade_date,
          quantity: sellForm.quantity,
          ...stockMovementMoney(sellForm),
          notes: sellForm.notes || undefined,
        };
        const movement = await createMovement(req);
        setWarnings(movement.warnings ?? []);

      } else if (isOptionTxnType) {
        const optionLinkKind = OPTION_LINK_KIND_BY_TXN_TYPE[txnType as OptionTxnType];
        const optionType = OPTION_TYPE_BY_TXN_TYPE[txnType as OptionTxnType];
        if (
          !optionForm.security_id ||
          !optionForm.trade_date ||
          !optionForm.gross_amount_usd ||
          !optionForm.gross_eur_amount ||
          optionForm.commission_eur === ""
        ) {
          setError("Symbol, date, gross USD, gross EUR, and commission EUR are required.");
          return;
        }

        const grossUsd = Number(optionForm.gross_amount_usd);
        const grossEur = Number(optionForm.gross_eur_amount);
        const derivedFxRate =
          Number.isFinite(grossUsd) && Number.isFinite(grossEur) && grossUsd > 0 && grossEur > 0
            ? (grossEur / grossUsd).toFixed(9)
            : null;

        const req: ManualMovementRequest = {
          txn_type: txnType as OptionTxnType,
          security_id: optionForm.security_id,
          account_id: optionForm.account_id || "_unassigned",
          trade_date: optionForm.trade_date,
          quantity: "0",
          gross: makeGross(optionForm.gross_amount_usd, "USD", optionForm.gross_eur_amount),
          fees: makeFeesInput(optionForm.commission_eur, "EUR"),
          fx: derivedFxRate ? { rate: derivedFxRate, rate_source: "MANUAL" } : undefined,
          option_position_id: optionForm.option_position_id.trim() || undefined,
          option_link_kind: optionLinkKind,
          option_type: optionType,
          option_strike: optionForm.option_strike ? Number(optionForm.option_strike) : undefined,
          option_expiration: optionForm.option_expiration || undefined,
          option_symbol: optionForm.option_symbol.trim() || undefined,
          option_close_date: optionForm.option_close_date || undefined,
          notes: optionForm.notes.trim() || undefined,
        };
        const movement = await createMovement(req);
        setWarnings(movement.warnings ?? []);

      } else {
        // TRANSFER — uses POST /api/portfolio/transfers, not /movements
        if (!transferForm.security_id || !transferForm.trade_date || !transferForm.quantity) {
          setError("Symbol, date, and quantity are required.");
          return;
        }
        if (transferForm.source_account_id === transferForm.dest_account_id) {
          setError("Source and destination accounts cannot be the same.");
          return;
        }
        const req: TransferRequest = {
          security_id: transferForm.security_id,
          trade_date: transferForm.trade_date,
          quantity: transferForm.quantity,
          source_account_id: transferForm.source_account_id,
          dest_account_id: transferForm.dest_account_id,
          cost_basis_override_eur: transferForm.carried_cost_basis || null,
          transfer_fee: transferForm.transfer_fees
            ? makeFeesInput(transferForm.transfer_fees, "EUR")
            : undefined,
          notes: transferForm.notes || undefined,
        };
        await createTransfer(req);
      }

      setSuccess(true);
    } catch (err) {
      const e = err as { status?: number; data?: { detail?: string; error?: string } };
      if (e.status === 409 && e.data?.error === "insufficient_shares") {
        setError(
          e.data?.detail ??
            "Insufficient shares in source account. The source account does not hold enough shares for this transfer.",
        );
      } else {
        setError(e.data?.detail ?? (err instanceof Error ? err.message : "Failed to create movement"));
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-[200] flex items-start justify-center overflow-auto bg-black/60 p-4"
      onClick={onClose}
    >
      <div
        className="mt-10 mb-10 w-full max-w-[640px] rounded-[var(--radius)] border border-border bg-bg-card"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Add movement"
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-border px-5 py-3">
          <h3 className="text-base font-semibold text-text">Add Movement</h3>
          <button type="button" onClick={onClose} aria-label="Close" className="text-text-muted hover:text-text">
            <X size={18} />
          </button>
        </div>

        <div className="px-5 py-4 space-y-5">
          {/* Type selector */}
          <div>
            <div className={labelCls}>Movement type *</div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
              {TXN_TYPES.map((t) => (
                <button
                  key={t.value}
                  type="button"
                  onClick={() => setTxnType(t.value)}
                  className={`rounded-[var(--radius)] border px-3 py-2 text-left text-sm transition-colors ${
                    txnType === t.value
                      ? "border-accent-blue/50 bg-accent-blue/10 text-accent-blue"
                      : "border-border text-text-muted hover:bg-bg-hover hover:text-text"
                  }`}
                >
                  <div className="font-medium">{t.label}</div>
                  <div className="text-xs opacity-70 mt-0.5 hidden sm:block">{t.description}</div>
                </button>
              ))}
            </div>
          </div>

          {/* Success state */}
          {success ? (
            <div className="space-y-3">
              <div className="rounded-[var(--radius)] border border-accent-green/30 bg-accent-green/5 px-4 py-3 text-sm">
                <p className="font-medium text-accent-green">✓ Movement recorded</p>
              </div>
              {warnings.length > 0 && (
                <div role="alert" className="rounded-[var(--radius)] border border-accent-orange/30 bg-accent-orange/5 px-4 py-3 text-sm">
                  <p className="font-medium text-accent-orange">⚠ Persistent warnings — saved with this movement</p>
                  {warnings.map((warning, i) => (
                    <p key={i} className="mt-1 text-text-muted">{warning.message}</p>
                  ))}
                </div>
              )}
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={onCreated}
                  className="rounded-[var(--radius)] bg-accent-green/15 px-4 py-1.5 text-sm text-accent-green hover:bg-accent-green/25"
                >
                  Done
                </button>
                <button
                  type="button"
                  onClick={() => { setSuccess(false); setError(null); setWarnings([]); }}
                  className="rounded-[var(--radius)] border border-border px-4 py-1.5 text-sm text-text-muted hover:bg-bg-hover"
                >
                  Add another
                </button>
              </div>
            </div>
          ) : loadingResources ? (
            <div className="text-sm text-text-muted">Loading symbols and accounts…</div>
          ) : txnType === "DIVIDEND" ? (
            /* Corporate action / dividend wizard — manages its own form and submit */
            <CorporateActionForm
              accounts={accounts}
              securities={securities}
              onSuccess={() => setSuccess(true)}
            />
          ) : (
            <form onSubmit={handleSubmit} className="space-y-4">
              {txnType === "BUY" && (
                <BuyForm form={buyForm} onChange={(f, context) => setBuyForm((s) => updateStockMovementFx(s, f, context))} accounts={accounts} securities={securities} />
              )}
              {txnType === "SELL" && (
                <SellForm form={sellForm} onChange={(f, context) => setSellForm((s) => updateStockMovementFx(s, f, context))} accounts={accounts} securities={securities} />
              )}
              {isOptionTxnType && (
                <OptionForm
                  txnType={txnType as OptionTxnType}
                  form={optionForm}
                  onChange={(f) => setOptionForm((s) => ({ ...s, ...f }))}
                  accounts={accounts}
                  securities={securities}
                />
              )}
              {txnType === "TRANSFER" && (
                <TransferForm form={transferForm} onChange={(f) => setTransferForm((s) => ({ ...s, ...f }))} accounts={accounts} securities={securities} />
              )}

              {error && (
                <div className="rounded-[var(--radius)] border border-accent-red/40 bg-accent-red/10 px-4 py-2 text-sm text-accent-red">
                  {error}
                </div>
              )}

              <div className="flex gap-2 border-t border-border/40 pt-4">
                <button
                  type="submit"
                  disabled={saving}
                  className="rounded-[var(--radius)] bg-accent-blue/15 px-4 py-1.5 text-sm text-accent-blue hover:bg-accent-blue/25 disabled:opacity-50"
                >
                  {saving ? "Saving…" : "Add movement"}
                </button>
                <button
                  type="button"
                  onClick={onClose}
                  disabled={saving}
                  className="rounded-[var(--radius)] border border-border px-4 py-1.5 text-sm text-text-muted hover:bg-bg-hover"
                >
                  Cancel
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
