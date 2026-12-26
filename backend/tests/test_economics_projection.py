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


def test_price_history_uses_complete_year_closes_and_minor_unit_normalization():
    import pandas as pd

    from src.projection_history import history_and_closes_from_frame, summarize_prices

    idx = pd.date_range("2020-01-01", "2025-12-31", freq="D")
    frame = pd.DataFrame({"Dividends": 0.0, "Close": 10000.0}, index=idx)
    frame.loc["2025-12-31", "Close"] = 20000
    _, closes = history_and_closes_from_frame(frame, 2026)
    result = summarize_prices([{
        "quantity": 10, "fx": .8, "currency": "GBP", "quote_currency": "GBp",
        "annual_close": closes,
    }], 2026)["3"]
    assert result["cagr"] == pytest.approx(2 ** (1 / 3) - 1)
    assert result["covered_symbols"] == result["total_symbols"] == 1
    assert 2025 in closes and closes[2025] == 20000


def test_price_history_does_not_use_early_year_close_when_year_end_prices_are_missing():
    import pandas as pd

    from src.projection_history import history_and_closes_from_frame

    index = pd.date_range("2020-01-01", "2025-12-31", freq="D")
    frame = pd.DataFrame({"Dividends": 0.0, "Close": 100.0}, index=index)
    frame.loc["2025-12-01":, "Close"] = float("nan")
    annual, closes = history_and_closes_from_frame(frame, 2026)
    assert 2025 in annual
    assert 2025 not in closes


@pytest.mark.parametrize("lookback", [3, 5, 10])
def test_option_average_includes_observed_zero_flow_years(lookback):
    from src.projection_history import summarize_options_income

    result = summarize_options_income(
        {year: 10 for year in range(2016, 2026) if year != 2024},
        current_year=2026,
        lookback=lookback,
        observed_start_year=2016,
        observed_end_year=2025,
        has_option_flows=True,
    )
    assert result["covered"] is True
    assert result["annual_income_eur"][2024] == 0
    assert result["average_income_eur"] == pytest.approx(10 * (lookback - 1) / lookback)


def test_option_history_requires_full_observed_window_and_preserves_negative_evidence():
    from src.projection_history import summarize_options_income

    partial = summarize_options_income(
        {2025: 120}, current_year=2026, lookback=3,
        observed_start_year=2024, observed_end_year=2025, has_option_flows=True,
    )
    assert partial["covered"] is False
    assert partial["average_income_eur"] is None

    negative = summarize_options_income(
        {2023: -30, 2024: -10, 2025: -20}, current_year=2026, lookback=3,
        observed_start_year=2023, observed_end_year=2025, has_option_flows=True,
    )
    assert negative["average_income_eur"] is None
    assert negative["negative_average"] is True
    assert negative["annual_income_eur"] == {2023: -30, 2024: -10, 2025: -20}


def test_dividend_deductions_require_explicit_withholding_and_include_fees():
    from src.projection_history import summarize_dividend_deductions

    complete = [{
        "id": f"d{year}", "txn_type": "DIVIDEND", "account_id": "a",
        "trade_date": f"{year}-06-01", "gross": {"eur_amount": "100"},
        "net": {"eur_amount": "80"},
        "withholding": {
            "source": {"amount_eur": "10"},
            "destination": {"amount_eur": "5"},
        },
    } for year in (2023, 2024, 2025)]
    result = summarize_dividend_deductions(
        complete, current_year=2026, lookback=3, account_ids=["a"],
        observed_start_year=2023, observed_end_year=2025,
    )
    assert result["available"] is True
    assert result["rate"] == pytest.approx(.2)
    assert result["withholding_eur"] == pytest.approx(45)
    assert result["fees_and_other_eur"] == pytest.approx(15)

    complete[1]["withholding"] = None
    missing = summarize_dividend_deductions(
        complete, current_year=2026, lookback=3, account_ids=["a"],
        observed_start_year=2023, observed_end_year=2025,
    )
    assert missing["available"] is False
    assert missing["rate"] is None
    assert missing["invalid_rows"] == 1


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


def test_scenario_summary_uses_account_scoped_ledger_and_observed_zero_options(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.portfolio import cosmos_portfolio, cosmos_securities
    from web import app as app_module

    year = datetime.now(timezone.utc).year
    movements = [
        {"id": "buy-start", "txn_type": "BUY", "account_id": "acct-a", "trade_date": f"{year - 3}-01-01"},
        {"id": "sell-end", "txn_type": "SELL", "account_id": "acct-a", "trade_date": f"{year - 1}-12-01"},
        {"id": "other-account", "txn_type": "BUY", "account_id": "acct-b", "trade_date": f"{year - 3}-01-01"},
    ]
    movements.extend({
        "id": f"div-{dividend_year}", "txn_type": "DIVIDEND", "account_id": "acct-a",
        "trade_date": f"{dividend_year}-06-01", "gross": {"eur_amount": "100"},
        "net": {"eur_amount": "80"},
        "withholding": {
            "source": {"amount_eur": "15"}, "destination": {"amount_eur": "0"},
        },
    } for dividend_year in range(year - 3, year))

    class Portfolio:
        def __init__(self, *_args):
            pass

        def get_all_movements_for_holdings(self):
            return movements

    class Securities:
        def __init__(self, *_args):
            pass

        def list_securities(self):
            return []

    cosmos = SimpleNamespace(
        portfolio_container=object(), container=object(), get_all_symbols=lambda: [],
    )
    monkeypatch.setattr(app_module, "_get_cosmos", lambda _: cosmos)
    monkeypatch.setattr(cosmos_portfolio, "CosmosPortfolioService", Portfolio)
    monkeypatch.setattr(cosmos_securities, "CosmosSecuritiesService", Securities)
    response = TestClient(app_module.app).post(
        "/api/economics/projection/scenario-summary",
        json={"year": year, "lookback": 3, "account_ids": ["acct-a"], "holdings": []},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["ledger"]["movement_count"] == 5
    assert result["options"]["average_income_eur"] == 0
    assert result["options"]["no_option_flows"] is True
    assert result["options"]["observed_start_year"] == year - 3
    assert result["options"]["observed_end_year"] == year - 1
    assert result["dividend_deductions"]["available"] is True
    assert result["dividend_deductions"]["rate"] == pytest.approx(.2)


@pytest.mark.parametrize("outside_window", [False, True])
def test_scenario_summary_only_blocks_on_invalid_option_amounts_in_window(monkeypatch, outside_window):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from src.portfolio import cosmos_portfolio, cosmos_securities
    from web import app as app_module

    year = datetime.now(timezone.utc).year
    option_year = year - 4 if outside_window else year - 1
    movements = [
        {"id": "window-start", "txn_type": "BUY", "account_id": "acct-a", "trade_date": f"{year - 3}-01-01"},
        {"id": "window-end", "txn_type": "BUY", "account_id": "acct-a", "trade_date": f"{year - 1}-12-01"},
        {
            "id": "option-missing-net",
            "txn_type": "CALL_SELL",
            "account_id": "acct-a",
            "trade_date": f"{option_year}-06-01",
        },
    ]

    class Portfolio:
        def __init__(self, *_args):
            pass

        def get_all_movements_for_holdings(self):
            return movements

    class Securities:
        def __init__(self, *_args):
            pass

        def list_securities(self):
            return []

    cosmos = SimpleNamespace(
        portfolio_container=object(), container=object(), get_all_symbols=lambda: [],
    )
    monkeypatch.setattr(app_module, "_get_cosmos", lambda _: cosmos)
    monkeypatch.setattr(cosmos_portfolio, "CosmosPortfolioService", Portfolio)
    monkeypatch.setattr(cosmos_securities, "CosmosSecuritiesService", Securities)
    monkeypatch.setattr(app_module, "_build_economics_report", lambda *_args, **_kwargs: {"monthly": []})
    monkeypatch.setattr(
        app_module,
        "build_option_position_linkage",
        lambda *_args, **_kwargs: {"scoped_option_moves_by_position_id": {}},
    )
    response = TestClient(app_module.app).post(
        "/api/economics/projection/scenario-summary",
        json={"year": year, "lookback": 3, "account_ids": ["acct-a"], "holdings": []},
    )
    assert response.status_code == 200
    options = response.json()["options"]
    assert options["covered"] is outside_window
    assert options["average_income_eur"] == (0 if outside_window else None)
    assert options["invalid_amount_movements"] == (0 if outside_window else 1)
    assert options["unlinked_movements"] == (0 if outside_window else 1)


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
