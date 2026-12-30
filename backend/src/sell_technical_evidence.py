"""Reproducible daily technical evidence for new covered calls and puts."""

import math
from datetime import datetime, timezone

import pandas as pd

from .dgi_metrics import calculate_bollinger_bands
from . import technicals_calculator as tc


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _divergences(close: pd.Series) -> dict:
    """Compare the last two confirmed five-bar close pivots in 60 sessions."""
    result = {"rsi": "unavailable", "macd": "unavailable"}
    if len(close) < 60 or close.tail(60).isna().any():
        return result
    if tc._HAS_PANDAS_TA:
        rsi = tc.ta.rsi(close, length=14)
        macd_data = tc.ta.macd(close, fast=12, slow=26, signal=9)
        macd = macd_data["MACD_12_26_9"] if macd_data is not None and "MACD_12_26_9" in macd_data else None
    else:
        rsi = tc._rsi(close)
        macd, _ = tc._macd(close)
    start = max(2, len(close) - 60)
    for name, indicator in (("rsi", rsi), ("macd", macd)):
        if indicator is None:
            continue
        found = []
        available = False
        for kind in ("low", "high"):
            pivots = []
            for i in range(start, len(close) - 2):
                window = close.iloc[i - 2:i + 3]
                if window.isna().any():
                    continue
                price = float(close.iloc[i])
                others = window.drop(window.index[2])
                if (kind == "low" and (price < others).all()) or (
                    kind == "high" and (price > others).all()
                ):
                    pivots.append(i)
            if len(pivots) < 2:
                continue
            a, b = pivots[-2:]
            x, y = _number(indicator.iloc[a]), _number(indicator.iloc[b])
            if x is None or y is None:
                continue
            available = True
            if kind == "low" and close.iloc[b] < close.iloc[a] and y > x:
                found.append("bullish")
            elif kind == "high" and close.iloc[b] > close.iloc[a] and y < x:
                found.append("bearish")
        result[name] = ", ".join(found) if found else ("none_detected" if available else "unavailable")
    return result


def build_sell_technical_evidence(history: pd.DataFrame, technicals: dict) -> dict:
    """Build an auditable snapshot without substituting missing inputs."""
    evidence = {
        "schema_version": 1,
        "source": "Yahoo Finance via yfinance",
        "calculated_at": datetime.now(timezone.utc).isoformat(),
        "bar_date": None,
        "bar_status": "unknown",
        "interval": "1d",
        "price": None,
        "rsi": None,
        "rsi_previous": None,
        "macd": None,
        "macd_signal": None,
        "macd_previous": None,
        "macd_signal_previous": None,
        "adx": None,
        "plus_di": None,
        "minus_di": None,
        "sma20": None,
        "sma50": None,
        "sma200": None,
        "bollinger": None,
        "volume": None,
        "levels": None,
        "divergences": {"rsi": "unavailable", "macd": "unavailable"},
    }
    if history is None or history.empty or "Close" not in history:
        return evidence

    evidence["bar_date"] = str(history.index[-1])[:10]
    osc = ((technicals.get("oscillators") or {}).get("indicators") or {})
    ma = ((technicals.get("moving_averages") or {}).get("indicators") or {})
    details = technicals.get("indicator_details") or {}
    for target, source in (("rsi", "RSI"), ("macd", "MACD.macd"), ("adx", "ADX")):
        evidence[target] = _number((osc.get(source) or {}).get("value"))
    for target, source in (("sma20", "SMA20"), ("sma50", "SMA50"), ("sma200", "SMA200")):
        evidence[target] = _number((ma.get(source) or {}).get("value"))
    for target, source in (
        ("rsi_previous", "RSI[1]"), ("macd_signal", "MACD.signal"),
        ("macd_previous", "MACD.macd[1]"), ("macd_signal_previous", "MACD.signal[1]"),
        ("plus_di", "ADX+DI"), ("minus_di", "ADX-DI"),
    ):
        evidence[target] = _number(details.get(source))

    close = pd.to_numeric(history["Close"], errors="coerce")
    evidence["price"] = _number(close.iloc[-1])
    if len(close) >= 20 and close.tail(20).notna().all():
        bands = calculate_bollinger_bands(close.tail(20).to_numpy())
        evidence["bollinger"] = {key: _number(value) for key, value in bands.items()}
    if "Volume" in history:
        volume = pd.to_numeric(history["Volume"], errors="coerce")
        current = _number(volume.iloc[-1])
        prior = volume.iloc[-21:-1]
        average = _number(prior.mean()) if len(prior) == 20 and prior.notna().all() else None
        evidence["volume"] = {
            "current": current,
            "prior_20_mean": average,
            "ratio": _number(current / average) if current is not None and average and average > 0 else None,
        }
    if len(history) >= 21 and {"High", "Low"}.issubset(history.columns):
        high = pd.to_numeric(history["High"].iloc[-21:-1], errors="coerce")
        low = pd.to_numeric(history["Low"].iloc[-21:-1], errors="coerce")
        if high.notna().all() and low.notna().all():
            evidence["levels"] = {
                "support_20": _number(low.min()),
                "resistance_20": _number(high.max()),
                "method": "Lowest low and highest high of the 20 bars before the latest bar",
            }
    if len(history) >= 2 and {"High", "Low"}.issubset(history.columns):
        high = _number(history["High"].iloc[-2])
        low = _number(history["Low"].iloc[-2])
        previous_close = _number(close.iloc[-2])
        if None not in (high, low, previous_close) and high >= low:
            pivot = (high + low + previous_close) / 3
            if evidence["levels"] is None:
                evidence["levels"] = {}
            evidence["levels"]["classic_pivots"] = {
                "reference_bar_date": str(history.index[-2])[:10],
                "pivot": pivot,
                "s1": 2 * pivot - high,
                "s2": pivot - (high - low),
                "s3": low - 2 * (high - pivot),
                "r1": 2 * pivot - low,
                "r2": pivot + (high - low),
                "r3": high + 2 * (pivot - low),
            }
    evidence["divergences"] = _divergences(close)
    return evidence
