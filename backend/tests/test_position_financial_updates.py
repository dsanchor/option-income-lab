"""Hermetic tests for position premium and buyback-cost updates."""

from copy import deepcopy

import pytest
from src.cosmos_db import CosmosDBService
from starlette.testclient import TestClient

POSITION_ID = "pos-123"


def _position(*, rolled: bool = True, buyback_cost=...):
    position = {
        "position_id": POSITION_ID,
        "source": {"source_type": "manual", "premium": 1.25},
    }
    if rolled:
        position["rolled_to"] = "pos-456"
    if buyback_cost is not ...:
        position["buyback_cost"] = buyback_cost
    return position


def _symbol_doc(position: dict | None = None) -> dict:
    return {
        "id": "config_AAPL",
        "symbol": "AAPL",
        "positions": [position or _position()],
    }


class RecordingContainer:
    def __init__(self, doc):
        self.doc = deepcopy(doc)
        self.replacements = []

    def replace_item(self, *, item, body):
        self.replacements.append((item, deepcopy(body)))
        self.doc = deepcopy(body)
        return deepcopy(self.doc)


def _service_with(doc: dict) -> tuple[CosmosDBService, RecordingContainer]:
    service = CosmosDBService.__new__(CosmosDBService)
    container = RecordingContainer(doc)
    service.container = container
    service.get_symbol = lambda symbol: deepcopy(container.doc) if symbol == "AAPL" else None
    return service, container


@pytest.mark.parametrize("premium", [0, 2.75])
def test_service_persists_premium_in_position_source(premium):
    service, container = _service_with(_symbol_doc())

    result = service.update_position_premium("AAPL", POSITION_ID, premium)

    assert result["positions"][0]["source"] == {
        "source_type": "manual",
        "premium": premium,
    }
    assert container.replacements[0][1]["positions"][0]["source"]["premium"] == premium


@pytest.mark.parametrize("buyback_cost", [0, 0.85])
def test_service_persists_buyback_cost_when_field_was_absent(buyback_cost):
    service, container = _service_with(_symbol_doc(_position(buyback_cost=...)))

    result = service.update_position_buyback_cost("AAPL", POSITION_ID, buyback_cost)

    assert result["positions"][0]["buyback_cost"] == buyback_cost
    assert container.replacements[0][1]["positions"][0]["buyback_cost"] == buyback_cost


def test_service_overwrites_existing_buyback_cost():
    service, container = _service_with(_symbol_doc(_position(buyback_cost=0.45)))

    result = service.update_position_buyback_cost("AAPL", POSITION_ID, 0.9)

    assert result["positions"][0]["buyback_cost"] == 0.9
    assert container.replacements[0][1]["positions"][0]["buyback_cost"] == 0.9


@pytest.mark.parametrize("initial_cost", [..., None, 0.45])
@pytest.mark.parametrize("buyback_cost", [0, 0.9])
def test_manually_closed_buyback_edit_round_trips_without_lifecycle_changes(
    initial_cost, buyback_cost
):
    position = {
        **_position(rolled=False, buyback_cost=initial_cost),
        "status": "active",
        "type": "call",
        "strike": 555.0,
        "expiration": "2026-12-18",
        "opened_at": "2026-11-17T18:41:56Z",
        "contracts": 2,
        "is_paper": True,
        "notes": "Keep execution history",
        "rolled_from": "previous-position",
    }
    doc = _symbol_doc(position)
    doc["positions"].append({"position_id": "unrelated", "status": "active"})
    service, container = _service_with(doc)
    service.close_position("AAPL", POSITION_ID)
    before = service.get_symbol("AAPL")

    result = service.update_position_buyback_cost("AAPL", POSITION_ID, buyback_cost)

    expected = deepcopy(before)
    expected["positions"][0]["buyback_cost"] = buyback_cost
    expected["updated_at"] = result["updated_at"]
    assert result == expected == service.get_symbol("AAPL")
    assert len(container.replacements) == 2


@pytest.mark.parametrize(
    "state",
    [
        {"status": "active"},
        {"status": "active", "close_reason": "manual"},
        {"status": "closed", "close_reason": "expired"},
        {"status": "closed", "close_reason": "assigned"},
        {"status": "closed"},
        {"status": "expired"},
        {"status": "assigned"},
        {},
    ],
)
def test_buyback_edit_rejects_non_buyback_states_without_writing(state):
    service, container = _service_with(
        _symbol_doc({**_position(rolled=False), **state})
    )
    before = service.get_symbol("AAPL")

    with pytest.raises(ValueError):
        service.update_position_buyback_cost("AAPL", POSITION_ID, 0.9)

    assert container.replacements == []
    assert service.get_symbol("AAPL") == before


class EndpointCosmos:
    def __init__(self, failure: Exception | None = None):
        self.failure = failure
        self.writes = []

    def get_symbol(self, symbol):
        if symbol == "AAPL":
            return {**_symbol_doc(), "exchange": "XNAS"}
        return None

    def _update(self, field, symbol, position_id, value):
        if self.failure:
            raise self.failure
        self.writes.append((field, symbol, position_id, value))
        position = _position(buyback_cost=None)
        if field == "premium":
            position["source"]["premium"] = value
        else:
            position["buyback_cost"] = value
        return _symbol_doc(position)

    def update_position_premium(self, symbol, position_id, premium):
        return self._update("premium", symbol, position_id, premium)

    def update_position_buyback_cost(self, symbol, position_id, buyback_cost):
        return self._update("buyback_cost", symbol, position_id, buyback_cost)


@pytest.fixture
def client_factory(monkeypatch):
    from web.app import app

    def make(cosmos):
        monkeypatch.setattr(app.state, "cosmos", cosmos, raising=False)
        return TestClient(app, raise_server_exceptions=False)

    return make


@pytest.mark.parametrize("closure", ["manual", "rolled"])
def test_api_buyback_edit_after_closure_persists_and_refreshes_display(
    client_factory, monkeypatch, closure
):
    from web.app import _build_economics_report, _compute_symbol_detail

    doc = _symbol_doc({
        **_position(rolled=False),
        "status": "active",
        "type": "call",
        "strike": 555.0,
        "expiration": "2026-12-18",
        "opened_at": "2026-11-17T18:41:56Z",
        "contracts": 2,
    })
    doc["exchange"] = "XNAS"
    doc["security_id"] = "XNAS:AAPL"
    cosmos, container = _service_with(doc)
    client = client_factory(cosmos)
    if closure == "manual":
        response = client.put(
            f"/api/symbols/aapl/positions/{POSITION_ID}/close",
            json={"close_reason": "manual", "buyback_cost": 0.45},
        )
        assert response.status_code == 200
    else:
        cosmos.roll_position("AAPL", POSITION_ID, "call", 560.0, "2027-01-15")
    before = cosmos.get_symbol("AAPL")
    movements = [
        {
            "id": txn_type, "doc_type": "ledger_txn", "txn_type": txn_type,
            "security_id": "XNAS:AAPL", "option_position_id": POSITION_ID,
            "account_id": "broker", "trade_date": "2026-11-17",
            "gross": {"amount": amount, "currency": "USD", "eur_amount": amount},
            "net": {"eur_amount": amount}, "fees": {"total_eur": "0"},
        }
        for txn_type, amount in [("CALL_SELL", "125"), ("CALL_BUY", "45")]
    ]
    report_before = _build_economics_report([before], movements=movements)

    response = client.patch(
        f"/api/symbols/aapl/positions/{POSITION_ID}/buyback_cost",
        json={"buyback_cost": 0},
    )

    assert response.status_code == 200, response.text
    expected = deepcopy(before)
    expected["positions"][0]["buyback_cost"] = 0.0
    expected["updated_at"] = response.json()["updated_at"]
    assert cosmos.get_symbol("AAPL") == expected
    assert response.json()["positions"][0]["buyback_cost"] == 0.0
    assert len(container.replacements) == 2
    monkeypatch.setattr(cosmos, "get_recent_activities", lambda *a, **kw: [])
    monkeypatch.setattr(cosmos, "get_recent_alerts", lambda *a, **kw: [])
    detail = _compute_symbol_detail(cosmos, "AAPL", section="options")
    assert detail["positions"][0]["display_buyback"] == 0.0
    assert detail["positions"][0]["display_premium"] == 1.25
    report_after = _build_economics_report(
        [cosmos.get_symbol("AAPL")], movements=movements,
    )
    assert report_after == report_before
    assert report_after["summary"]["total_premium_usd"] == 125.0
    assert report_after["summary"]["total_buyback_usd"] == 45.0
    assert report_after["summary"]["net_income_eur"] == 80.0


@pytest.mark.parametrize(
    "field,path,value",
    [
        ("premium", "premium", 0),
        ("premium", "premium", 3.5),
        ("buyback_cost", "buyback_cost", 0),
        ("buyback_cost", "buyback_cost", 1.1),
    ],
)
def test_valid_financial_update_returns_200_and_writes(
    client_factory, field, path, value
):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/aapl/positions/{POSITION_ID}/{path}",
        json={field: value},
    )

    assert response.status_code == 200
    assert cosmos.writes == [(field, "AAPL", POSITION_ID, float(value))]


INVALID_VALUES = [None, True, False, "not-a-number", -0.01, "NaN", "Infinity"]


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
@pytest.mark.parametrize("value", INVALID_VALUES)
def test_invalid_financial_value_returns_400_without_write(
    client_factory, field, path, value
):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}",
        json={field: value},
    )

    assert (response.status_code, cosmos.writes) == (400, [])


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
def test_missing_financial_value_returns_400_without_write(client_factory, field, path):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}", json={}
    )

    assert response.status_code == 400
    assert cosmos.writes == []


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
def test_malformed_json_returns_400_without_write(client_factory, field, path):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}",
        content=b'{"broken":',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert cosmos.writes == []


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
def test_non_object_json_returns_400_without_write(client_factory, field, path):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}", json=[1.0]
    )

    assert response.status_code == 400
    assert cosmos.writes == []


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_number_returns_400_without_write(
    client_factory, field, path, literal
):
    cosmos = EndpointCosmos()
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}",
        content=f'{{"{field}": {literal}}}'.encode(),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert cosmos.writes == []


@pytest.mark.parametrize("field,path", [("premium", "premium"), ("buyback_cost", "buyback_cost")])
@pytest.mark.parametrize(
    "failure,expected_status",
    [
        (ValueError("Symbol not found"), 404),
        (ValueError("Position not found"), 404),
        (RuntimeError("Cosmos unavailable"), 503),
    ],
)
def test_financial_update_preserves_service_error_status(
    client_factory, field, path, failure, expected_status
):
    cosmos = EndpointCosmos(failure)
    client = client_factory(cosmos)

    response = client.patch(
        f"/api/symbols/AAPL/positions/{POSITION_ID}/{path}",
        json={field: 1.0},
    )

    assert response.status_code == expected_status
    assert cosmos.writes == []
