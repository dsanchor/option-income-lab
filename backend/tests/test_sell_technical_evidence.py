import asyncio
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from src.sell_technical_evidence import build_sell_technical_evidence, _divergences
from src.technicals_calculator import TechnicalsCalculator
from src.yfinance_data_provider import YFinanceDataProvider


def _history(count=230):
    close = np.arange(count, dtype=float) + 100
    return pd.DataFrame(
        {"Open": close, "High": close + 2, "Low": close - 2,
         "Close": close, "Volume": np.full(count, 1000.0)},
        index=pd.date_range("2025-01-01", periods=count, freq="B"),
    )


def test_snapshot_contains_auditable_indicators_and_prior_bar_levels():
    history = _history()
    technicals = TechnicalsCalculator().compute_all(history)
    evidence = build_sell_technical_evidence(history, technicals)
    close = history.Close.to_numpy()
    assert evidence["bar_date"] == str(history.index[-1].date())
    assert evidence["bar_status"] == "unknown"
    assert evidence["bollinger"]["mid"] == pytest.approx(close[-20:].mean())
    assert evidence["bollinger"]["upper"] == pytest.approx(close[-20:].mean() + 2 * close[-20:].std())
    assert evidence["volume"]["ratio"] == pytest.approx(1)
    assert evidence["levels"]["support_20"] == history.Low.iloc[-21:-1].min()
    assert evidence["levels"]["resistance_20"] == history.High.iloc[-21:-1].max()
    pivot = evidence["levels"]["classic_pivots"]
    assert pivot["reference_bar_date"] == str(history.index[-2].date())
    assert pivot["pivot"] == pytest.approx((history.High.iloc[-2] + history.Low.iloc[-2] + close[-2]) / 3)
    assert evidence["macd_signal"] is not None
    json.dumps(evidence, allow_nan=False)


def test_missing_or_insufficient_data_is_not_fabricated():
    empty = build_sell_technical_evidence(pd.DataFrame(), {})
    assert empty["bollinger"] is None
    assert empty["divergences"]["rsi"] == "unavailable"
    history = _history(21)
    history.loc[history.index[-1], "Volume"] = 0
    history.loc[history.index[-21:-1], "Volume"] = 0
    result = build_sell_technical_evidence(history, {})
    assert result["volume"]["current"] == 0
    assert result["volume"]["ratio"] is None
    assert result["sma200"] is None
    assert result["divergences"]["macd"] == "unavailable"
    history.iloc[-1, history.columns.get_loc("Close")] = np.nan
    assert build_sell_technical_evidence(history, {})["bollinger"] is None


def test_divergence_requires_confirmed_pivots_and_compares_indicator_at_pivot(monkeypatch):
    close = pd.Series(np.full(70, 100.0))
    close.iloc[20] = 90
    close.iloc[40] = 85
    rsi = pd.Series(np.full(70, 50.0))
    rsi.iloc[20], rsi.iloc[40] = 20, 30
    monkeypatch.setattr("src.technicals_calculator._HAS_PANDAS_TA", False)
    monkeypatch.setattr("src.technicals_calculator._rsi", lambda _: rsi)
    monkeypatch.setattr("src.technicals_calculator._macd", lambda _: (rsi, rsi))
    assert _divergences(close) == {"rsi": "bullish", "macd": "bullish"}
    close.iloc[40] = 100
    close.iloc[-1] = 80
    assert _divergences(close)["rsi"] == "unavailable"


def test_provider_builds_snapshot_from_same_trimmed_history(monkeypatch):
    history = _history()
    extra = history.iloc[[-1]].copy()
    extra.index = [history.index[-1] + pd.Timedelta(days=1)]
    extra["Close"] = np.nan

    class Ticker:
        info = {}
        recommendations_summary = None
        dividends = pd.Series(dtype=float)

        def history(self, **kwargs):
            return pd.concat([history, extra])

    monkeypatch.setattr("src.yfinance_data_provider.yf", SimpleNamespace(Ticker=lambda _: Ticker()))
    provider = YFinanceDataProvider(fetcher=None)

    async def chain(_):
        return "{}"

    monkeypatch.setattr(provider, "_build_options_chain", chain)
    data = asyncio.run(provider.fetch_all("TEST"))
    evidence = json.loads(data["sell_technical_evidence"])
    technicals = json.loads(data["technicals"])
    assert evidence["bar_date"] == str(history.index[-1].date())
    assert evidence["price"] == technicals["price"] == history.Close.iloc[-1]
    assert evidence["rsi"] == (technicals["oscillators"]["indicators"].get("RSI") or {}).get("value")
