"""Historical fixed-holdings dividend reference, not a reconstruction of past holdings."""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Annotated

import yfinance as yf
from pydantic import BaseModel, ConfigDict, Field


class HistorySummaryRow(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    quantity: float = Field(ge=0, le=1e12)
    fx: float | None = Field(default=None, gt=0, le=1e6)
    annual: dict[int, Annotated[float, Field(ge=0, le=1e10)]]


class HistorySummaryRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    year: int = Field(ge=1900, le=9999)
    holdings: list[HistorySummaryRow] = Field(max_length=10000)

_lock = threading.Lock()
_symbol_locks = [threading.Lock() for _ in range(32)]
_cache: dict[tuple[str, int], tuple[float, dict]] = {}
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="projection-history")


def history_from_frame(frame, current_year: int) -> dict:
    """Use full calendar years only, preserving zero dividends in covered years."""
    annual: dict[int, float] = {}
    if frame is None or frame.empty or "Dividends" not in frame:
        return annual
    for year in range(current_year - 11, current_year):
        rows = frame[frame.index.year == year]
        if (len(rows) < 200 or rows.index.min().dayofyear > 10
                or rows.index.max().dayofyear < 355 or rows.index.month.nunique() != 12):
            continue
        values = rows["Dividends"]
        if any(not math.isfinite(float(x)) or float(x) < 0 for x in values):
            continue
        annual[year] = float(values.sum())
    return annual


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
            annual = history_from_frame(frame, year)
            result = {"annual": annual, "error": None if annual else "No complete years available"}
        except Exception:  # noqa: BLE001 - provider failures must leave manual scenarios usable
            result = {"annual": {}, "error": "Dividend history unavailable"}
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
            results[symbol] = {"annual": {}, "error": "History request timed out; reload to retry"}
            continue
        try:
            results[symbol] = future.result()
        except Exception:  # noqa: BLE001 - individual provider failures must not break the batch
            results[symbol] = {"annual": {}, "error": "Dividend history unavailable"}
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
        included = [r for r in rows if r.get("fx") is not None and all(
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
