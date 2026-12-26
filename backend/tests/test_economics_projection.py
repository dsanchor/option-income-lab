import pytest
from pydantic import ValidationError

from src.economics_projection import ProjectionScenario, forecast


def test_zero_growth_and_reinvestment_are_not_double_counted():
    result = forecast(ProjectionScenario(invested=1200, dividend_income=120, new_purchase_yield=.1, monthly_contribution=10, dividend_reinvest=1))
    first = result["rows"][0]
    assert first["portfolio"] == pytest.approx(1200 + first["contributions"] + first["reinvested"])
    assert first["available"] == pytest.approx(0)
    assert first["dividends"] == pytest.approx(first["original_income"] + first["contribution_income"] + first["reinvestment_income"])
    assert first["reinvestment_income"] > 0


def test_new_purchase_yield_with_no_initial_holdings():
    rows = forecast(ProjectionScenario(monthly_contribution=100, new_purchase_yield=.12))["rows"]
    assert rows[0]["contributions"] == pytest.approx(1200)
    assert rows[0]["dividends"] == pytest.approx(66)
    assert rows[0]["contribution_income"] == pytest.approx(66)
    assert rows[0]["portfolio"] == pytest.approx(1200)


@pytest.mark.parametrize("growth", [.1, 0, -.5, -1])
def test_original_base_and_organic_growth_reconcile(growth):
    row = forecast(ProjectionScenario(dividend_income=100, tax_drag=.2, dividend_growth=growth))["rows"][0]
    assert row["original_base_income"] == pytest.approx(80)
    assert row["organic_growth_income"] == pytest.approx(row["original_income"] - 80)
    assert row["original_income"] == pytest.approx(row["dividends"])
    if growth < 0:
        assert row["organic_growth_income"] < 0


def test_options_compound_monthly_without_dividend_tax():
    rows = forecast(ProjectionScenario(options_income=120, options_growth=1, tax_drag=.9))["rows"]
    assert rows[0]["options"] > 120
    assert rows[1]["options"] == pytest.approx(2 * rows[0]["options"])
    assert rows[0]["available"] == pytest.approx(rows[0]["options"])


def test_growth_tax_cash_and_options():
    row = forecast(ProjectionScenario(invested=1000, cash=50, dividend_income=100, tax_drag=.2, options_income=120, appreciation=.12))["rows"][0]
    assert row["portfolio"] == pytest.approx(1170)
    assert row["dividends"] == pytest.approx(80)
    assert row["options"] == pytest.approx(120)
    assert row["available"] == pytest.approx(200)


def test_negative_growth_and_validation():
    rows = forecast(ProjectionScenario(invested=1000, dividend_income=100, dividend_growth=-.5))["rows"]
    assert rows[1]["dividends"] == pytest.approx(rows[0]["dividends"] / 2)
    with pytest.raises(ValidationError):
        ProjectionScenario(appreciation=float("nan"))
    with pytest.raises(ValidationError):
        ProjectionScenario(years=11)


def test_history_complete_years_and_income_weighted_growth():
    import pandas as pd

    from src.projection_history import cagr, history_from_frame, summarize

    idx = pd.date_range("2019-01-01", "2023-12-31", freq="D")
    frame = pd.DataFrame({"Dividends": 0.0}, index=idx)
    frame.loc["2019-06-01", "Dividends"] = 1
    frame.loc["2022-06-01", "Dividends"] = 2
    annual = history_from_frame(frame, 2024)
    assert annual[2020] == 0
    rows = [
        {"quantity": 100, "fx": 1, "annual": annual},
        {"quantity": 1, "fx": 1, "annual": {2019: 10, 2020: 0, 2021: 0, 2022: 5, 2023: 0}},
        {"quantity": 1, "fx": 1, "annual": {2019: 0, 2020: 0, 2021: 0, 2022: 5, 2023: 0}},
    ]
    result = summarize(rows, 2023)["3"]
    assert result["cagr"] == pytest.approx((210 / 110) ** (1 / 3) - 1)
    assert cagr(1, 0, 3) == -1
    assert cagr(0, 1, 3) is None
    frame = frame.drop(frame.loc["2019-01-01":"2019-01-20"].index)
    assert 2019 not in history_from_frame(frame, 2024)


def test_forecast_api_validation():
    from fastapi.testclient import TestClient

    from web.app import app

    client = TestClient(app)
    response = client.post("/api/economics/projection/forecast", json={"years": 5, "invested": 1000})
    assert response.status_code == 200
    assert len(response.json()["rows"]) == 5
    assert client.post("/api/economics/projection/forecast", json={"years": 7}).status_code == 422
    assert client.post("/api/economics/projection/forecast", json={"tax_drag": 2}).status_code == 422
    assert client.post("/api/economics/projection/forecast", json={"new_purchase_yield": -0.01}).status_code == 422
    assert client.post("/api/economics/projection/forecast", json={"options_growth": -1.01}).status_code == 422


def test_history_batch_has_bounded_wait(monkeypatch):
    from threading import Event

    from src import projection_history

    release = Event()
    monkeypatch.setattr(projection_history, "fetch_history", lambda *_: (
        release.wait(5), {"annual": {}, "error": None}
    )[1])
    try:
        result = projection_history.fetch_history_batch(["TEST_TIMEOUT"], timeout=.01)
        assert result["TEST_TIMEOUT"]["error"].startswith("History request timed out")
    finally:
        release.set()


def test_reference_account_scope_and_provider_failure(monkeypatch):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src import projection_history
    from src.portfolio import cosmos_portfolio, cosmos_securities, holdings_service
    from web import app as app_module

    calls = []

    class Holdings:
        def __init__(self, *_args):
            pass

        def compute_holdings(self, account_id=None):
            calls.append(account_id)
            return {"holdings": [{"security_id": "XNYS:ABC", "ticker": "ABC", "total_shares": "2", "remaining_cost_basis_eur": "100", "cost_basis_status": "COMPLETE"}]}

    class Securities:
        def __init__(self, *_args):
            pass

        def get_security(self, _key):
            return {"exchange_mic": "XNYS", "listing_currency": "USD"}

    cosmos = SimpleNamespace(portfolio_container=object(), container=object(), get_symbol=lambda _: {
        "security_id": "XNYS:ABC", "pricing_cache": {"status": "ok", "price_eur": 60,
        "price_currency": "USD", "quote_currency": "USD", "fx_rate": "0.9", "fetched_at": "2026-01-01"}})
    monkeypatch.setattr(app_module, "_get_cosmos", lambda _: cosmos)
    monkeypatch.setattr(cosmos_portfolio, "CosmosPortfolioService", lambda *_: object())
    monkeypatch.setattr(cosmos_securities, "CosmosSecuritiesService", Securities)
    monkeypatch.setattr(holdings_service, "HoldingsService", Holdings)
    monkeypatch.setattr(projection_history, "fetch_history", lambda *_: {"annual": {}, "error": "Dividend history unavailable"})
    client = TestClient(app_module.app)
    response = client.get("/api/economics/projection/reference?account_id=a,b&history=true")
    assert response.status_code == 200
    result = response.json()
    assert calls == ["a", "b"]
    assert result["holdings"][0]["quantity"] == 4
    assert result["holdings"][0]["value_eur"] == 240
    assert result["holdings"][0]["error"] == "Dividend history unavailable"
    assert result["history"]["5"]["cagr"] is None


def test_reference_storage_failure(monkeypatch):
    from fastapi.testclient import TestClient

    from web import app as app_module

    def unavailable(_request):
        raise RuntimeError("Storage unavailable")

    monkeypatch.setattr(app_module, "_get_cosmos", unavailable)
    response = TestClient(app_module.app).get("/api/economics/projection/reference")
    assert response.status_code == 503


def test_history_batches_cover_all_unique_provider_symbols(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src import projection_history
    from src.portfolio import cosmos_portfolio, cosmos_securities, holdings_service
    from web import app as app_module

    year = datetime.now(timezone.utc).year
    fetched = []

    class Holdings:
        def __init__(self, *_args):
            pass

        def compute_holdings(self, account_id=None):
            return {"holdings": [
                {"security_id": f"XNYS:T{i:02}", "ticker": f"T{i:02}", "total_shares": "1",
                 "remaining_cost_basis_eur": "10", "cost_basis_status": "COMPLETE"}
                for i in range(33)
            ]}

    class Securities:
        def __init__(self, *_args):
            pass

        def get_security(self, security_id):
            return {"exchange_mic": "XNYS", "listing_currency": "USD",
                    "provider_symbols": {"yfinance": "T00" if security_id.endswith("T32") else security_id[5:]}}

    cosmos = SimpleNamespace(portfolio_container=object(), container=object(), get_symbol=lambda ticker: {
        "security_id": f"XNYS:{ticker}", "pricing_cache": {"status": "ok", "price_eur": 10,
        "price_currency": "USD", "quote_currency": "USD", "fx_rate": "1"}})
    monkeypatch.setattr(app_module, "_get_cosmos", lambda _: cosmos)
    monkeypatch.setattr(cosmos_portfolio, "CosmosPortfolioService", lambda *_: object())
    monkeypatch.setattr(cosmos_securities, "CosmosSecuritiesService", Securities)
    monkeypatch.setattr(holdings_service, "HoldingsService", Holdings)

    def fake_fetch(symbol, _year=None):
        fetched.append(symbol)
        return {"annual": {y: 2 if y == year - 6 else 3 for y in range(year - 11, year)}, "error": None}

    monkeypatch.setattr(projection_history, "fetch_history", fake_fetch)
    client = TestClient(app_module.app)
    first = client.get("/api/economics/projection/reference?history=true").json()
    assert first["history_next_offset"] == 30
    assert len(fetched) == 30
    assert sum(row["history_status"] == "pending" for row in first["holdings"]) == 2
    second = client.get("/api/economics/projection/reference?history=true&history_offset=30").json()
    assert second["history_next_offset"] is None
    assert len(fetched) == len(set(fetched)) == 32
    prior = {row["security_id"]: row for row in first["holdings"]}
    combined = [prior[row["security_id"]] if row["history_status"] == "pending" else row
                for row in second["holdings"]]
    request = {"year": year, "holdings": [
        {"quantity": row["quantity"], "fx": row["fx"], "annual": row["annual"]} for row in combined
    ]}
    summary = client.post("/api/economics/projection/history-summary", json=request)
    assert summary.status_code == 200
    assert summary.json()["history"]["5"]["covered_symbols"] == 33
    assert summary.json()["history"]["5"]["cagr"] == pytest.approx((3 / 2) ** (1 / 5) - 1)
    assert client.get("/api/economics/projection/reference?history=true&history_offset=-1").status_code == 422
