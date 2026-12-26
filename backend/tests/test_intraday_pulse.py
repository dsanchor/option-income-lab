import asyncio
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.intraday_pulse import compare_pulse, current_moneyness, pulse_status_signature
from src.intraday_pulse_job import PulseRunError, run_intraday_pulse

NOW = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
IDENTITY = {
    "position_id": "p1",
    "symbol": "MSFT",
    "option_type": "call",
    "strike": 100,
    "expiration": "2026-12-18",
}
BASELINE = {
    **IDENTITY,
    "activity_id": "a1",
    "timestamp": "2026-12-01T15:00:00Z",
    "underlying_price": 100,
    "delta": 0.3,
    "pnl_pct": 20,
}


def observation(value, as_of="2026-12-01T15:55:00Z"):
    return {"value": value, "as_of": as_of}


@pytest.mark.parametrize(
    ("side", "expected"), [("call", "deteriorating"), ("put", "improving")]
)
def test_price_direction_is_strategy_relative(side, expected):
    identity = {**IDENTITY, "option_type": side}
    result = compare_pulse(
        identity=identity, baseline={**BASELINE, **identity},
        evidence={"price": observation(101)}, now=NOW,
    )
    assert result["state"] == expected
    assert result["level"] == 2


@pytest.mark.parametrize(
    ("side", "price", "expected"),
    [("call", 98, "OTM"), ("call", 99, "ATM"), ("call", 101, "ATM"),
     ("call", 102, "ITM"), ("put", 98, "ITM"), ("put", 99, "ATM"),
     ("put", 101, "ATM"), ("put", 102, "OTM")],
)
def test_current_moneyness_follows_one_percent_monitor_rule(side, price, expected):
    assert current_moneyness(price, 100, side) == expected


def test_conflicting_components_are_mixed():
    result = compare_pulse(
        identity=IDENTITY, baseline=BASELINE,
        evidence={"price": observation(101), "pnl_pct": observation(25)}, now=NOW,
    )
    assert result["state"] == "mixed"


@pytest.mark.parametrize(
    "value,as_of",
    [(float("nan"), "2026-12-01T15:55:00Z"),
     (101, "2026-12-01T15:00:00Z"),
     (101, "2026-12-01T16:01:00Z"),
     (101, None)],
)
def test_invalid_or_stale_evidence_is_unavailable(value, as_of):
    result = compare_pulse(
        identity=IDENTITY, baseline=BASELINE,
        evidence={"price": observation(value, as_of)}, now=NOW,
    )
    assert result["state"] == "unavailable"


def test_wrong_contract_and_small_moves():
    evidence = {"price": observation(100.1)}
    assert compare_pulse(
        identity={**IDENTITY, "strike": 105}, baseline=BASELINE,
        evidence=evidence, now=NOW,
    )["state"] == "unavailable"
    assert compare_pulse(
        identity=IDENTITY, baseline=BASELINE, evidence=evidence, now=NOW,
    )["state"] == "unchanged"


def test_job_overwrites_bounded_documents_and_fetches_once_per_symbol(monkeypatch):
    class Cosmos:
        def __init__(self):
            self.docs = {"OLD": {"records": {"closed": {}}}}
            self.writes = []
            self.activity_id = "a1"
            self.positions = [
                {"position_id": "p1", "type": "call", "strike": 100,
                 "expiration": "2026-12-18", "status": "active"},
                {"position_id": "p2", "type": "put", "strike": 90,
                 "expiration": "2026-12-18", "status": "active"},
            ]

        def list_symbols(self):
            return [{"symbol": "MSFT", "exchange": "XNAS", "positions": self.positions}]

        def get_intraday_pulse_documents(self):
            return dict(self.docs)

        def delete_intraday_pulse_document(self, symbol):
            del self.docs[symbol]

        def put_intraday_pulse_document(self, symbol, records):
            self.docs[symbol] = {"records": records}
            self.writes.append(records)

        def get_recent_activities(self, symbol, agent, **kwargs):
            pos = next(p for p in self.positions if p["position_id"] == kwargs["position_id"])
            return [{
                "id": self.activity_id, "symbol": symbol, "position_id": pos["position_id"],
                "option_type": pos["type"], "strike": pos["strike"],
                "expiration": pos["expiration"], "activity": "WAIT",
                "timestamp": BASELINE["timestamp"], "underlying_price": 100,
            }]

        def get_position_snapshots(self, *_args, **_kwargs):
            return []

    calls = []
    monkeypatch.setattr(
        "src.intraday_pulse_job._fetch_yf_info",
        lambda symbol: calls.append(symbol) or {
            "regularMarketPrice": 101, "regularMarketTime": NOW.timestamp() - 60,
        },
    )
    cosmos = Cosmos()
    cache = type("Cache", (), {"get": lambda self, symbol: None})()
    asyncio.run(run_intraday_pulse(cosmos, cache, now=NOW))
    assert calls == ["MSFT"]
    assert set(cosmos.docs) == {"MSFT"}
    assert set(cosmos.docs["MSFT"]["records"]) == {"p1", "p2"}
    asyncio.run(run_intraday_pulse(cosmos, cache, now=NOW))
    assert len(cosmos.writes) == 1
    cosmos.activity_id = "new"
    cosmos.positions.pop()
    asyncio.run(run_intraday_pulse(cosmos, cache, now=NOW))
    assert set(cosmos.docs["MSFT"]["records"]) == {"p1"}
    assert cosmos.docs["MSFT"]["records"]["p1"]["baseline"]["activity_id"] == "new"


def test_option_fetch_timestamps_do_not_prove_field_freshness():
    from src.intraday_pulse_job import _option_evidence

    chain = {"calls": {"20261218": {"100.0": {
        "bid": 1, "ask": 2, "delta": 0.3,
        "_meta": {"quote_asof": NOW.isoformat(), "greeks_asof": NOW.isoformat()},
    }}}}
    assert _option_evidence(chain, IDENTITY, {"premium_received": 2}, NOW) == {}


def test_independent_timestamped_option_evidence_uses_mark_not_ask_for_pnl():
    from src.intraday_pulse_job import _option_evidence

    timestamp = "2026-12-01T15:55:00Z"
    chain = {"calls": {"20261218": {"100.0": {
        "bid": 1.0, "ask": 1.5, "delta": 0.4,
        "_meta": {"delta_source": "provider",
                  "field_asof": {"bid": timestamp, "ask": timestamp, "delta": timestamp}},
    }}}}
    evidence = _option_evidence(chain, IDENTITY, {"premium_received": 2}, NOW)
    assert evidence["pnl_pct"]["value"] == pytest.approx(37.5)
    assert evidence["pnl_pct"]["ask"] == 1.5
    result = compare_pulse(identity=IDENTITY, baseline=BASELINE, evidence=evidence, now=NOW)
    assert result["state"] == "mixed"


def test_stale_component_does_not_invalidate_fresh_component():
    result = compare_pulse(
        identity=IDENTITY, baseline=BASELINE, now=NOW,
        evidence={"price": observation(102, "2026-12-01T15:00:00Z"),
                  "delta": observation(0.4)},
    )
    assert result["state"] == "deteriorating"
    assert set(result["components"]) == {"delta"}


@pytest.mark.parametrize("chain", [
    {"calls": []},
    {"calls": {"20261218": []}},
    {"calls": {"20261218": {"100.0": {"_meta": "invalid"}}}},
    {"calls": {"20261218": {"100.0": {"_meta": {"field_asof": []}}}}},
])
def test_malformed_option_chain_metadata_is_unavailable(chain):
    from src.intraday_pulse_job import _option_evidence

    assert _option_evidence(chain, IDENTITY, BASELINE, NOW) == {}


def test_option_evidence_uses_canonical_number_and_greek_guards():
    from src.intraday_pulse_job import _option_evidence

    timestamp = "2026-12-01T15:55:00Z"
    contract = {
        "bid": "1", "ask": 1.5, "delta": 0.4,
        "_meta": {"delta_source": "provider", "greeks_valid": False,
                  "field_asof": {"bid": timestamp, "ask": timestamp, "delta": timestamp}},
    }
    chain = {"calls": {"20261218": {"100.0": contract}}}
    assert _option_evidence(chain, IDENTITY, {"premium_received": 2}, NOW) == {}


class _PulseCosmos:
    def __init__(self):
        self.positions = [
            {"position_id": "p1", "type": "call", "strike": 100,
             "expiration": "2026-12-18", "status": "active"},
            {"position_id": "p2", "type": "put", "strike": 90,
             "expiration": "2026-12-18", "status": "active"},
        ]
        self.records = {}
        for position in self.positions:
            identity = {
                "symbol": "MSFT", "position_id": position["position_id"],
                "option_type": position["type"], "strike": position["strike"],
                "expiration": position["expiration"],
            }
            self.records[position["position_id"]] = {
                "identity": identity, "baseline": {**identity, "activity_id": "old"},
                "evidence": {"price": observation(99)},
            }
        self.docs = {"MSFT": {"records": deepcopy(self.records)}}
        self.broken = set()
        self.writes = []

    def list_symbols(self):
        return [{"symbol": "MSFT", "exchange": "XNAS", "positions": self.positions}]

    def get_intraday_pulse_documents(self):
        return deepcopy(self.docs)

    def delete_intraday_pulse_document(self, symbol):
        del self.docs[symbol]

    def put_intraday_pulse_document(self, symbol, records):
        self.docs[symbol] = {"records": deepcopy(records)}
        self.writes.append(deepcopy(records))

    def get_recent_activities(self, symbol, agent, **kwargs):
        position_id = kwargs["position_id"]
        if position_id in self.broken:
            raise RuntimeError("baseline read failed")
        position = next(p for p in self.positions if p["position_id"] == position_id)
        return [{
            "id": f"new-{position_id}", "symbol": symbol, "position_id": position_id,
            "option_type": position["type"], "strike": position["strike"],
            "expiration": position["expiration"], "activity": "WAIT",
            "timestamp": BASELINE["timestamp"], "underlying_price": 100,
        }]

    def get_position_snapshots(self, *_args, **_kwargs):
        return []


class _EmptyCache:
    def get(self, symbol):
        return None


def _fresh_info(_symbol):
    return {"regularMarketPrice": 101, "regularMarketTime": NOW.timestamp() - 60}


def test_one_failed_baseline_preserves_it_and_updates_other_position(monkeypatch):
    cosmos = _PulseCosmos()
    cosmos.broken.add("p1")
    monkeypatch.setattr("src.intraday_pulse_job._fetch_yf_info", _fresh_info)
    with pytest.raises(PulseRunError) as error:
        asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW))
    assert error.value.summary == {"positions": 1, "failed": 1, "cleanup_failed": 0}
    records = cosmos.docs["MSFT"]["records"]
    assert records["p1"] == cosmos.records["p1"]
    assert records["p2"]["baseline"]["activity_id"] == "new-p2"


def test_provider_failure_preserves_last_good_and_reports_failure(monkeypatch):
    cosmos = _PulseCosmos()
    monkeypatch.setattr("src.intraday_pulse_job._fetch_yf_info", lambda symbol: None)
    with pytest.raises(PulseRunError) as error:
        asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW))
    assert error.value.summary["failed"] == 2
    assert cosmos.docs["MSFT"]["records"] == cosmos.records
    assert cosmos.writes == []


def test_failed_symbol_does_not_prevent_later_symbol_updates(monkeypatch):
    class Cosmos(_PulseCosmos):
        def __init__(self):
            super().__init__()
            self.positions.append({
                "position_id": "p3", "type": "call", "strike": 100,
                "expiration": "2026-12-18", "status": "active",
            })

        def list_symbols(self):
            return [
                {"symbol": "AAPL", "exchange": "XNAS", "positions": self.positions[2:]},
                {"symbol": "MSFT", "exchange": "XNAS", "positions": self.positions[:2]},
            ]

    calls = []

    def fetch(symbol):
        calls.append(symbol)
        return None if symbol == "AAPL" else _fresh_info(symbol)

    monkeypatch.setattr("src.intraday_pulse_job._fetch_yf_info", fetch)
    cosmos = Cosmos()
    with pytest.raises(PulseRunError) as error:
        asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW))
    assert error.value.summary == {"positions": 2, "failed": 1, "cleanup_failed": 0}
    assert calls == ["AAPL", "MSFT"]
    assert cosmos.docs["MSFT"]["records"]["p2"]["baseline"]["activity_id"] == "new-p2"


def test_provider_timeout_is_bounded_and_coalesces_hung_requests(monkeypatch):
    cosmos = _PulseCosmos()
    release = threading.Event()
    calls = []

    def blocked(symbol):
        calls.append(symbol)
        release.wait(5)
        return _fresh_info(symbol)

    monkeypatch.setattr("src.intraday_pulse_job._fetch_yf_info", blocked)
    monkeypatch.setattr("src.intraday_pulse_job._PROVIDER_TIMEOUT_SECONDS", 0.03)
    start = time.monotonic()
    try:
        for _ in range(2):
            with pytest.raises(PulseRunError):
                asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW))
        assert time.monotonic() - start < 1
        assert calls == ["MSFT"]
        assert cosmos.docs["MSFT"]["records"] == cosmos.records
    finally:
        release.set()
        from src.intraday_pulse_job import _fetch_lock, _fetches

        until = time.monotonic() + 1
        while time.monotonic() < until:
            with _fetch_lock:
                pending = "MSFT" in _fetches
            if not pending:
                break
            time.sleep(0.005)
        assert not pending


def test_disabled_monitor_positions_are_not_fetched(monkeypatch):
    cosmos = _PulseCosmos()
    cosmos.broken.add("p1")
    calls = []
    monkeypatch.setattr(
        "src.intraday_pulse_job._fetch_yf_info",
        lambda symbol: calls.append(symbol) or _fresh_info(symbol),
    )
    config = {"scheduler": {"agents": {"open_call_monitor": False}}}
    asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW, config=config))
    assert calls == ["MSFT"]
    assert set(cosmos.docs["MSFT"]["records"]) == {"p2"}
    config["scheduler"]["agents"]["open_put_monitor"] = False
    asyncio.run(run_intraday_pulse(cosmos, _EmptyCache(), now=NOW, config=config))
    assert calls == ["MSFT"]
    assert cosmos.docs == {}


def test_signature_changes_only_on_revision_or_freshness_change():
    from datetime import timedelta

    record = {
        "identity": IDENTITY, "baseline": BASELINE,
        "evidence": {"price": observation(101)},
    }
    documents = {"MSFT": {"_etag": "v1", "records": {"p1": record}}}
    signature = pulse_status_signature(documents, {}, NOW)
    assert signature == pulse_status_signature(documents, {}, NOW + timedelta(minutes=5))
    assert signature != pulse_status_signature(documents, {}, NOW + timedelta(minutes=16))
    documents["MSFT"]["_etag"] = "v2"
    assert signature != pulse_status_signature(documents, {}, NOW)
    assert pulse_status_signature(documents, {"open_call_monitor": False}, NOW) is None


def test_scheduler_exposes_failure_count_and_clears_after_success():
    from src.scheduler_registry import TaskRegistry

    registry = TaskRegistry()
    attempts = []

    def job():
        attempts.append(1)
        if len(attempts) == 1:
            raise PulseRunError({"positions": 1, "failed": 2, "cleanup_failed": 0})

    registry.register("intraday_pulse", "Pulse", "intraday_pulse", "* * * * *", job)
    registry.initialize_all(SimpleNamespace(config={}), NOW)
    try:
        for expected_error in (True, False):
            assert registry.trigger_task_now("intraday_pulse")["success"]
            deadline = time.monotonic() + 2
            while registry.get_task("intraday_pulse").running and time.monotonic() < deadline:
                time.sleep(0.01)
            metadata = registry.get_all_task_metadata()[0]
            assert metadata["running"] is False
            if expected_error:
                assert "2 positions failed" in metadata["last_error"]
            else:
                assert metadata["last_error"] is None
    finally:
        registry.shutdown()


def test_dashboard_status_exposes_pulse_signature_without_building_dashboard(monkeypatch):
    from starlette.testclient import TestClient

    from web import app as web_app

    class Cosmos:
        calls = 0

        def get_all_activities(self, limit):
            return []

        def get_intraday_pulse_documents(self):
            self.calls += 1
            return {"MSFT": {"_etag": "one", "records": {"p1": {
                "identity": IDENTITY, "baseline": BASELINE,
                "evidence": {"price": observation(101)},
            }}}}

    cosmos = Cosmos()
    scheduler = SimpleNamespace(config={"scheduler": {}}, registry=None)
    monkeypatch.setattr(web_app.app.state, "scheduler", scheduler, raising=False)
    monkeypatch.setattr(web_app.app.state, "cosmos", cosmos, raising=False)
    monkeypatch.setattr(
        web_app, "_compute_dashboard_data", lambda *_args: pytest.fail("unexpected dashboard query")
    )
    client = TestClient(web_app.app)
    signature = client.get("/api/dashboard/status").json()["pulse_signature"]
    assert isinstance(signature, str) and len(signature) == 64
    scheduler.config["scheduler"]["agents"] = {
        "open_call_monitor": False, "open_put_monitor": False,
    }
    assert client.get("/api/dashboard/status").json()["pulse_signature"] is None
    assert cosmos.calls == 1
