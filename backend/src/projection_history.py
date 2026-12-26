"""Historical fixed-holdings dividend reference, not a reconstruction of past holdings."""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

import yfinance as yf
from pydantic import BaseModel, ConfigDict, Field

from src.symbol_pricing import normalize_quote_price


class HistorySummaryRow(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    quantity: float = Field(ge=0, le=1e12)
    fx: float | None = Field(default=None, gt=0, le=1e6)
    annual: dict[int, Annotated[float, Field(ge=0, le=1e10)]]
    annual_close: dict[int, Annotated[float, Field(gt=0, le=1e10)]] = Field(default_factory=dict)
    currency: str | None = None
    quote_currency: str | None = None
    dividend_eligible: bool = True


class HistorySummaryRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    year: int = Field(ge=1900, le=9999)
    holdings: list[HistorySummaryRow] = Field(max_length=10000)


class ScenarioHistoryRequest(HistorySummaryRequest):
    lookback: Literal[3, 5, 10] = 5
    account_ids: list[str] = Field(default_factory=list, max_length=100)


_lock = threading.Lock()
_symbol_locks = [threading.Lock() for _ in range(32)]
_cache: dict[tuple[str, int], tuple[float, dict]] = {}
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="projection-history")


def _valid_positive(value) -> bool:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(numeric) and numeric > 0


def history_and_closes_from_frame(frame, current_year: int) -> tuple[dict, dict]:
    """Return full-calendar-year gross DPS and split-adjusted, non-dividend closes."""
    annual: dict[int, float] = {}
    closes: dict[int, float] = {}
    if frame is None or frame.empty:
        return annual, closes
    for year in range(current_year - 11, current_year):
        rows = frame[frame.index.year == year]
        if (len(rows) < 200 or rows.index.min().dayofyear > 10
                or rows.index.max().dayofyear < 355 or rows.index.month.nunique() != 12):
            continue
        if "Dividends" in rows:
            values = rows["Dividends"]
            if not any(not math.isfinite(float(x)) or float(x) < 0 for x in values):
                annual[year] = float(values.sum())
        if "Close" in rows:
            close_rows = rows.loc[rows["Close"].map(_valid_positive)]
            close_rows = close_rows.loc[close_rows.index.dayofyear >= 355]
            if not close_rows.empty:
                closes[year] = float(close_rows.sort_index().iloc[-1]["Close"])
    return annual, closes


def history_from_frame(frame, current_year: int) -> dict:
    """Use complete calendar years only, preserving zero dividends in covered years."""
    return history_and_closes_from_frame(frame, current_year)[0]


def fetch_history(symbol: str, year: int | None = None) -> dict:
    # Striped locks coalesce concurrent requests while allowing bounded parallel fetches.
    year = year or datetime.now(timezone.utc).year
    key = (symbol, year)
    with _symbol_locks[hash(symbol) % len(_symbol_locks)]:
        with _lock:
            cached = _cache.get(key)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]
        try:
            frame = yf.Ticker(symbol).history(
                start=f"{year - 11}-01-01", end=f"{year}-01-01",
                auto_adjust=False, actions=True, timeout=10,
            )
            annual, closes = history_and_closes_from_frame(frame, year)
            result = {
                "annual": annual,
                "annual_close": closes,
                "error": None if annual or closes else "No complete years available",
            }
        except Exception:  # noqa: BLE001 - provider failures must leave manual scenarios usable
            result = {"annual": {}, "annual_close": {}, "error": "Dividend and price history unavailable"}
        with _lock:
            if len(_cache) >= 256:
                _cache.pop(next(iter(_cache)))
            _cache[key] = (time.monotonic(), result)
        return result


def fetch_history_batch(symbols: list[str], year: int | None = None, timeout: float = 90) -> dict[str, dict]:
    """Fetch one bounded batch without waiting indefinitely for stuck providers."""
    if len(symbols) > 30:
        raise ValueError("History batches may contain at most 30 symbols")
    futures = {symbol: _executor.submit(fetch_history, symbol, year) for symbol in symbols}
    done, _ = wait(futures.values(), timeout=timeout)
    results = {}
    for symbol, future in futures.items():
        if future not in done:
            future.cancel()
            results[symbol] = {"annual": {}, "annual_close": {}, "error": "History request timed out; reload to retry"}
            continue
        try:
            results[symbol] = future.result()
        except Exception:  # noqa: BLE001 - individual provider failures must not break the batch
            results[symbol] = {"annual": {}, "annual_close": {}, "error": "Dividend and price history unavailable"}
    return results


def cagr(start: float, end: float, years: int) -> float | None:
    if start <= 0 or end < 0 or not math.isfinite(start) or not math.isfinite(end):
        return None
    return (end / start) ** (1 / years) - 1


def summarize(rows: list[dict], year: int) -> dict:
    """Calculate an income-weighted CAGR on matched complete histories and constant FX."""
    result = {}
    for horizon in (3, 5, 10):
        start, end = year - 1 - horizon, year - 1
        included = [r for r in rows if r.get("dividend_eligible", True) and r.get("fx") is not None and all(
            y in r["annual"] for y in range(start, end + 1)
        )]
        initial = sum(r["quantity"] * r["fx"] * r["annual"][start] for r in included)
        final = sum(r["quantity"] * r["fx"] * r["annual"][end] for r in included)
        total = sum(r["quantity"] for r in rows)
        result[str(horizon)] = {
            "cagr": cagr(initial, final, horizon), "start_year": start, "end_year": end,
            "covered_symbols": len(included), "total_symbols": len(rows),
            "covered_shares": sum(r["quantity"] for r in included), "total_shares": total,
            "covered_income_eur": final,
        }
    return result


def summarize_prices(rows: list[dict], year: int) -> dict:
    """Compute fixed-current-holdings price CAGR, excluding dividends and FX changes."""
    result = {}
    for horizon in (3, 5, 10):
        start, end = year - 1 - horizon, year - 1
        included = []
        for row in rows:
            if row.get("fx") is None or not row.get("quote_currency") or not row.get("currency"):
                continue
            prices = row.get("annual_close", {})
            if not all(y in prices for y in range(start, end + 1)):
                continue
            try:
                start_price = normalize_quote_price(prices[start], row["quote_currency"])
                end_price = normalize_quote_price(prices[end], row["quote_currency"])
            except (TypeError, ValueError):
                continue
            if (start_price[1] != row["currency"] or end_price[1] != row["currency"]
                    or start_price[0] <= 0 or end_price[0] <= 0):
                continue
            included.append((row, float(start_price[0]), float(end_price[0])))

        initial = sum(row["quantity"] * row["fx"] * price
                      for row, price, _ in included)
        final = sum(row["quantity"] * row["fx"] * price
                    for row, _, price in included)
        result[str(horizon)] = {
            "cagr": cagr(initial, final, horizon),
            "start_year": start,
            "end_year": end,
            "covered_symbols": len(included),
            "total_symbols": len(rows),
            "covered_shares": sum(row["quantity"] for row, _, _ in included),
            "total_shares": sum(row.get("quantity", 0) for row in rows),
            "covered_start_value_eur": initial,
            "covered_end_value_eur": final,
        }
    return result


def summarize_options_income(
    annual: dict[int, float],
    *,
    current_year: int,
    lookback: int,
    observed_start_year: int | None,
    observed_end_year: int | None,
    has_option_flows: bool,
) -> dict:
    """Average net option cash flows over covered complete years, including zero years."""
    start_year, end_year = current_year - lookback, current_year - 1
    years = list(range(start_year, end_year + 1))
    covered = (
        observed_start_year is not None
        and observed_end_year is not None
        and observed_start_year <= start_year
        and observed_end_year >= end_year
    )
    annual_values = {year: annual.get(year, 0.0) if covered else annual.get(year) for year in years}
    flows = [value for value in annual.values() if math.isfinite(value) and value != 0]
    no_flows = not has_option_flows and not flows
    values = [annual_values[year] for year in years]
    average = sum(values) / lookback if covered and all(v is not None and math.isfinite(v) for v in values) else None
    if no_flows:
        average = 0.0
    growth = None
    if covered and all(value is not None and value > 0 for value in values):
        growth = cagr(values[0], values[-1], lookback - 1)
        if growth is not None and not -1 <= growth <= 1:
            growth = None
    if average is not None and average < 0:
        average = None
    return {
        "start_year": start_year,
        "end_year": end_year,
        "annual_income_eur": annual_values,
        "observed_start_year": observed_start_year,
        "observed_end_year": observed_end_year,
        "covered": covered,
        "average_income_eur": average,
        "growth": growth,
        "no_option_flows": no_flows,
        "negative_average": covered and sum(values) / lookback < 0 if all(v is not None for v in values) else False,
    }


def summarize_dividend_deductions(
    movements: list[dict],
    *,
    current_year: int,
    lookback: int,
    account_ids: list[str] | None = None,
    observed_start_year: int | None = None,
    observed_end_year: int | None = None,
) -> dict:
    """Derive effective cash-dividend deductions only from complete ledger evidence."""
    start_year, end_year = current_year - lookback, current_year - 1
    selected_accounts = set(account_ids or [])
    gross_total = Decimal(0)
    net_total = Decimal(0)
    withholding_total = Decimal(0)
    invalid_rows = 0
    included = 0

    def amount(value) -> Decimal | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            result = Decimal(str(value).strip())
        except (InvalidOperation, AttributeError, ValueError):
            return None
        return result if result.is_finite() else None

    def movement_year(value) -> int | None:
        if not isinstance(value, str) or not value.strip():
            return None
        raw = value.strip()
        try:
            return date.fromisoformat(raw[:10]).year
        except ValueError:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).year
            except ValueError:
                return None

    for movement in movements:
        if (movement.get("is_deleted") is True or movement.get("deleted_at") is not None
                or movement.get("correction_status") not in (None, "", "ACTIVE")):
            continue
        if movement.get("txn_type") != "DIVIDEND":
            continue
        account = str(movement.get("account_id") or "_unassigned").strip()
        if selected_accounts and account not in selected_accounts:
            continue
        if movement.get("ca_group_id") and movement.get("ca_leg_type") != "CASH_DIVIDEND":
            continue
        year = movement_year(movement.get("trade_date"))
        if year is None:
            invalid_rows += 1
            continue
        if year < start_year or year > end_year:
            continue
        gross_data = movement.get("gross")
        gross_data = gross_data if isinstance(gross_data, dict) else {}
        net_data = movement.get("net")
        net_data = net_data if isinstance(net_data, dict) else {}
        gross = amount(gross_data.get("eur_amount"))
        net = amount(net_data.get("eur_amount"))
        withholding = movement.get("withholding")
        if (gross is None or net is None or not isinstance(withholding, dict)
                or "source" not in withholding or "destination" not in withholding):
            invalid_rows += 1
            continue
        withholding_amount = Decimal(0)
        valid = True
        for side in ("source", "destination"):
            detail = withholding[side]
            if detail is None:
                continue
            if not isinstance(detail, dict) or (value := amount(detail.get("amount_eur"))) is None:
                valid = False
                break
            withholding_amount += value
        if not valid or gross < 0 or net < 0 or withholding_amount < 0:
            invalid_rows += 1
            continue
        gross_total += gross
        net_total += net
        withholding_total += withholding_amount
        included += 1

    bounds_cover = (
        observed_start_year is not None
        and observed_end_year is not None
        and observed_start_year <= start_year
        and observed_end_year >= end_year
    )
    deductions = gross_total - net_total
    rate = deductions / gross_total if gross_total > 0 else None
    available = (
        bounds_cover and invalid_rows == 0 and included > 0 and rate is not None
        and Decimal(0) <= rate <= Decimal(1)
    )
    return {
        "start_year": start_year,
        "end_year": end_year,
        "available": available,
        "rate": float(rate) if available else None,
        "gross_eur": float(gross_total),
        "net_eur": float(net_total),
        "deductions_eur": float(deductions),
        "withholding_eur": float(withholding_total),
        "fees_and_other_eur": float(deductions - withholding_total),
        "cash_dividend_rows": included,
        "invalid_rows": invalid_rows,
        "observed_start_year": observed_start_year,
        "observed_end_year": observed_end_year,
        "ledger_window_covered": bounds_cover,
    }
