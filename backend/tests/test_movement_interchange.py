"""Hermetic export -> CSV parser -> preview -> commit -> ledger readback."""

import csv
import io
import json
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

import pytest
from azure.cosmos.exceptions import (
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.portfolio.cosmos_portfolio import CosmosPortfolioService
from src.portfolio.cosmos_securities import CosmosSecuritiesService
from src.portfolio.movement_csv import HEADERS, fingerprint, parse_movements
from web.portfolio_routes import router


class MemoryContainer:
    def __init__(self, partition):
        self.partition = partition
        self.docs = {}
        self.reads = 0
        self.fail_query = False
        self.fail_create_id = None
        self.lose_response_id = None
        self.batch_calls = 0
        self.fail_replace_once_id = None

    def create_item(self, body):
        if len(json.dumps(body).encode()) > 2_000_000:
            raise ValueError("Cosmos document size limit")
        key = body[self.partition], body["id"]
        if body["id"] == self.fail_create_id:
            raise RuntimeError("injected write failure")
        if key in self.docs:
            raise CosmosResourceExistsError(message="already exists")
        self.docs[key] = deepcopy(body)
        if body["id"] == self.lose_response_id:
            raise RuntimeError("response lost after successful create")
        return deepcopy(body)

    def upsert_item(self, body):
        self.docs[body[self.partition], body["id"]] = deepcopy(body)
        return deepcopy(body)

    def read_item(self, item, partition_key):
        if (partition_key, item) not in self.docs:
            raise CosmosResourceNotFoundError(message="not found")
        return deepcopy(self.docs[partition_key, item])

    def replace_item(self, item, body, **kwargs):
        if item == self.fail_replace_once_id:
            self.fail_replace_once_id = None
            raise RuntimeError("session save failed after ledger commit")
        self.docs[body[self.partition], item] = deepcopy(body)
        return deepcopy(body)

    def delete_item(self, item, partition_key):
        del self.docs[partition_key, item]

    def query_items(self, query="", parameters=None, **kwargs):
        self.reads += 1
        if self.fail_query:
            raise RuntimeError("injected unavailable ledger")
        rows = list(self.docs.values())
        for doc_type in ("ledger_txn", "account", "security_master"):
            if f"doc_type = '{doc_type}'" in query:
                rows = [r for r in rows if r.get("doc_type") == doc_type]
        if "IS_DEFINED(c.positions)" in query:
            rows = [r for r in rows if "positions" in r]
        if "NOT IS_DEFINED(c.deleted_at)" in query:
            rows = [r for r in rows if "deleted_at" not in r]
        if "c.correction_status = 'ACTIVE'" in query:
            rows = [r for r in rows if r.get("correction_status", "ACTIVE") == "ACTIVE"]
        for parameter in parameters or []:
            field = parameter["name"].lstrip("@")
            value = parameter["value"]
            if field in {"account_id", "security_id", "ca_group_id"}:
                rows = [r for r in rows if r.get(field) == value]
        return iter(deepcopy(rows))

    def execute_item_batch(self, batch_operations, partition_key):
        self.batch_calls += 1
        original = deepcopy(self.docs)
        try:
            for operation in batch_operations:
                assert operation[0] == "create"
                self.create_item(operation[1][0])
        except Exception:
            self.docs = original
            raise


def environment():
    portfolio = MemoryContainer("account_id")
    sessions = MemoryContainer("session_id")
    symbols = MemoryContainer("symbol")
    svc = CosmosPortfolioService(portfolio, sessions, symbols)
    securities = CosmosSecuritiesService(symbols)
    security = securities.create_security({
        "ticker": "AAA", "exchange_mic": "XNAS", "company_name": "Alpha International",
        "listing_currency": "USD",
    })
    for account_id in ("acct_a", "acct_b"):
        portfolio.create_item({
            "id": account_id, "account_id": account_id, "doc_type": "account",
            "name": account_id, "broker": "other", "currency": "EUR",
        })
    app = FastAPI()
    app.state.cosmos = SimpleNamespace(
        portfolio_container=portfolio, import_sessions_container=sessions, container=symbols,
    )
    app.include_router(router)
    return SimpleNamespace(
        portfolio=portfolio, sessions=sessions, symbols=symbols, svc=svc,
        security_id=security["security_id"], client=TestClient(app),
    )


def movement(index=1, **overrides):
    return {
        "id": f"mvt_source_{index}", "doc_type": "ledger_txn", "account_id": "acct_a",
        "security_id": "XNAS:AAA", "ticker": "AAA", "txn_type": "BUY",
        "trade_date": "2026-09-10", "settlement_date": "2026-09-12",
        "quantity": "1.234", "gross": {
            "amount": "123456789.1234567890123456789012345", "currency": "USD",
            "eur_amount": "111111110.21111111011111111101111105",
        },
        "fees": {"total": "0", "currency": "USD", "total_eur": "0"},
        "net": {
            "amount": "123456789.1234567890123456789012345", "currency": "USD",
            "eur_amount": "111111110.21111111011111111101111105",
        },
        "withholding": {"source": None, "destination": None},
        "fx": {"rate": "0.9000000000000000001", "rate_source": "BROKER"},
        "cost_basis_status": "COMPLETE", "import_source": "manual",
        "correction_status": "ACTIVE", "notes": "=SUM(A1:A5); áé\nsecond line",
        **overrides,
    }


def export(env, **params):
    response = env.client.get("/api/portfolio/movements/export", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def upload(env, content, **defaults):
    response = env.client.post(
        "/api/import/sessions", files={"file": ("movements.csv", content, "text/csv")},
        data=defaults,
    )
    assert response.status_code == 201, response.text
    session = response.json()
    assert session["detected_format"] == "movements_v1"
    return session["session_id"]


def preview(env, session):
    response = env.client.post(f"/api/import/sessions/{session}/preview")
    assert response.status_code == 200, response.text
    return response.json()["preview"]


def commit(env, session):
    return env.client.post(f"/api/import/sessions/{session}/commit")


def edit_csv(content, edit):
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")), delimiter=";")
    rows = list(reader)
    edit(rows)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=HEADERS, delimiter=";")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def add_groups(env):
    env.svc.create_corporate_action({
        "account_id": "acct_a", "security_id": env.security_id,
        "event_type": "DIVIDEND_WITH_SCRIP", "payment_date": "2026-09-20",
        "legs": [
            {"leg_type": "CASH_DIVIDEND", "gross": {"amount": "10", "currency": "EUR", "eur_amount": "10"}},
            {
                "leg_type": "SHARE_ACQUISITION", "quantity": "2",
                "gross": {"amount": "0", "currency": "EUR", "eur_amount": "0"},
                "share_fmv": {
                    "valuation_date": "2026-09-20", "currency": "EUR", "amount": "20",
                    "source": "BROKER", "reference": "broker statement",
                },
            },
        ],
    })
    for index, txn_type, account_id, peer in (
        (90, "TRANSFER_OUT", "acct_a", 91), (91, "TRANSFER_IN", "acct_b", 90),
    ):
        env.portfolio.create_item(movement(
            index, txn_type=txn_type, account_id=account_id, quantity="1",
            transfer_group_id="trf_source", transfer_peer_id=f"mvt_source_{peer}",
            transfer_source_account_id="acct_a", transfer_dest_account_id="acct_b",
            transfer_cost_basis_eur="42.1234567890123",
            transfer_cost_basis_derived_eur="41.111111111",
            transfer_cost_basis_overridden=True,
            transfer_fee={"amount": "1.25", "currency": "USD", "eur_amount": "1.13"},
            cost_basis_status=None,
        ))


def test_complete_mixed_export_roundtrip_all_pages_precision_and_replay():
    source, target = environment(), environment()
    for index in range(65):
        source.portfolio.create_item(movement(
            index, account_id="_unassigned" if index == 64 else "acct_a" if index % 2 else "acct_b",
        ))
    for index, txn_type in enumerate(("SELL", "DIVIDEND", "CALL_SELL", "CALL_BUY", "PUT_SELL", "PUT_BUY"), 70):
        kwargs = {"txn_type": txn_type, "cost_basis_status": None}
        if txn_type == "DIVIDEND":
            kwargs.update(
                quantity=None,
                withholding={
                    "source": {"amount": "1.00000000001", "currency": "USD", "amount_eur": "0.900000000009", "rate_pct": "15"},
                    "destination": {"amount_eur": "0", "rate_pct": "0"},
                },
            )
        if txn_type.startswith(("CALL", "PUT")):
            kwargs.update(
                quantity="0", option_type="call" if txn_type.startswith("CALL") else "put",
                option_strike="100.123456789012345678901", option_expiration="2027-01-15",
                option_symbol="AAA270115", option_close_date="2026-09-10",
                option_link_kind="OPEN_SELL" if txn_type.endswith("SELL") else "CLOSE_BUY",
            )
        source.portfolio.create_item(movement(index, **kwargs))
    add_groups(source)
    # Audit rows must never be exported.
    for index, fields in ((200, {"correction_status": "VOIDED"}), (201, {"correction_status": "SUPERSEDED"}), (202, {"deleted_at": "2026-10-01"})):
        source.portfolio.create_item(movement(index, **fields))
    start_reads = source.portfolio.reads
    data = export(source, scope="all", account_id="no_such_account", date_from="2099-01-01")
    assert source.portfolio.reads - start_reads == 1
    assert data["count"] == 75
    assert data["linked_added_count"] == 0
    assert "'=SUM" in data["csv"]
    session = upload(target, data["csv"].encode("utf-8"), account_id="acct_b", currency="GBP")
    summary = target.client.get(f"/api/import/sessions/{session}").json()["staged_summary"]
    assert summary["currencies"] == ["EUR", "USD"]
    p = preview(target, session)
    assert p["blockers"] == []
    assert len(p["movements"]) == 75
    assert any(w["type"] == "PROBABLE_DUPLICATE" for w in p["warnings"])
    result = commit(target, session)
    assert result.status_code == 200, result.text
    assert result.json()["committed_count"] == 75
    config = target.symbols.read_item("config_AAA", "AAA")
    assert config["watchlist"] == {
        "covered_call": False, "cash_secured_put": False, "buy_tracker": False,
    }
    assert commit(target, session).json() == result.json()
    original = {m["id"]: m for m in source.svc.read_interchange_movements() if m.get("correction_status") == "ACTIVE"}
    restored = {m["id"]: m for m in target.svc.read_interchange_movements()}
    assert set(original) == set(restored)
    for key, original_movement in original.items():
        assert fingerprint(original_movement) == fingerprint(restored[key]), key
    assert restored["mvt_source_1"]["quantity"] == "1.234"
    assert restored["mvt_source_1"]["gross"] == original["mvt_source_1"]["gross"]
    assert restored["mvt_source_1"]["notes"] == original["mvt_source_1"]["notes"]
    assert target.portfolio.batch_calls == 1
    shares = next(m for m in restored.values() if m.get("ca_leg_type") == "SHARE_ACQUISITION")
    assert shares["cost_basis_status"] == "ZERO_COST"
    assert shares["gross"]["eur_amount"] == "0"
    assert shares["share_fmv"]["eur_amount"] == "20.000000"
    assert restored["mvt_source_91"]["transfer_fee"]["eur_amount"] == "1.13"

    reordered = edit_csv(data["csv"], lambda rows: rows.reverse())
    second = upload(target, reordered, account_id="unrelated_target_default")
    p = preview(target, second)
    assert p["movements"] == [] and p["blockers"] == [] and p["skipped_rows"] == 75
    assert commit(target, second).json()["skipped_count"] == 75
    subset = edit_csv(data["csv"], lambda rows: rows.__setitem__(slice(None), [r for r in rows if r["source_movement_id"] == "mvt_source_1"]))
    third = upload(target, subset)
    assert preview(target, third)["skipped_rows"] == 1
    assert commit(target, third).json()["committed_count"] == 0
    normalized = edit_csv(subset.decode(), lambda rows: rows[0].update(
        quantity=rows[0]["quantity"] + "0", **{"gross.amount": rows[0]["gross.amount"] + "0"},
    ))
    fourth = upload(target, normalized)
    assert preview(target, fourth)["skipped_rows"] == 1


def test_filtered_export_exact_membership_and_visible_group_completion():
    env = environment()
    env.portfolio.create_item(movement(1))
    env.portfolio.create_item(movement(2, txn_type="SELL"))
    env.portfolio.create_item(movement(3, trade_date="2025-01-01"))
    add_groups(env)
    data = export(
        env, scope="filtered", txn_type="TRANSFER_OUT", account_id="acct_a",
        date_from="2026-09-01", date_to="2026-09-30", symbol_query="international",
    )
    assert data["matched_count"] == 1
    assert data["count"] == 2 and data["linked_added_count"] == 1
    assert data["completed_groups"] == [{"kind": "transfer", "id": "trf_source", "added_count": 1}]
    dividends = export(env, scope="filtered", txn_type="DIVIDEND")
    assert dividends["matched_count"] == 2  # includes the scrip BUY
    assert dividends["linked_added_count"] == 0
    buy = export(env, scope="filtered", txn_type="BUY", date_to="2026-09-15", date_from="2026-09-01")
    assert [m["id"] for m in parse_movements(buy["csv"].encode())] == ["mvt_source_1"]
    empty = export(env, scope="filtered", symbol_query="does-not-exist")
    assert empty["count"] == 0


def test_source_id_conflicts_revalidated_at_commit_without_overwrite():
    source, target = environment(), environment()
    source.portfolio.create_item(movement())
    data = export(source)["csv"]
    session = upload(target, data.encode())
    assert preview(target, session)["blockers"] == []
    target.portfolio.create_item(movement(notes="a concurrent change"))
    response = commit(target, session)
    assert response.status_code == 409
    assert response.json()["blockers"][0]["code"] == "SOURCE_ID_CONFLICT"
    assert target.portfolio.read_item("mvt_source_1", "acct_a")["notes"] == "a concurrent change"
    assert preview(target, session)["blockers"][0]["code"] == "SOURCE_ID_CONFLICT"


@pytest.mark.parametrize("change", [
    {"notes": "different"}, {"account_id": "acct_b"}, {"correction_status": "VOIDED"},
    {"deleted_at": "2026-01-01"}, {"gross": {"amount": "0", "currency": "USD", "eur_amount": "0"}},
])
def test_source_identity_is_global_and_never_overwrites(change):
    source, target = environment(), environment()
    source.portfolio.create_item(movement())
    target.portfolio.create_item(movement(**change))
    session = upload(target, export(source)["csv"].encode())
    assert preview(target, session)["blockers"][0]["code"] == "SOURCE_ID_CONFLICT"
    assert commit(target, session).status_code == 409


def test_two_economics_identical_source_ids_preserved_with_advisory_only():
    source, target = environment(), environment()
    for index in (1, 2):
        source.portfolio.create_item(movement(index))
    session = upload(target, export(source)["csv"].encode())
    p = preview(target, session)
    assert p["blockers"] == []
    assert len(p["warnings"]) == 1
    assert commit(target, session).json()["committed_count"] == 2
    assert len(target.svc.read_interchange_movements()) == 2
    assert target.svc.get_movement("mvt_source_2", "acct_a")["warnings"][0]["type"] == "PROBABLE_DUPLICATE"


@pytest.mark.parametrize("missing", ["account", "security", "position"])
def test_unresolved_references_visible_in_preview_and_block_entire_commit(missing):
    source, target = environment(), environment()
    source.portfolio.create_item(movement(**({"option_position_id": "pos_missing"} if missing == "position" else {})))
    if missing == "account":
        target.portfolio.delete_item("acct_a", "acct_a")
    elif missing == "security":
        target.symbols.docs.clear()
    session = upload(target, export(source)["csv"].encode())
    p = preview(target, session)
    assert p["blockers"][0]["code"] == f"UNRESOLVED_{missing.upper()}"
    assert commit(target, session).status_code == 409
    assert target.svc.read_interchange_movements() == []


@pytest.mark.parametrize("kind", ["transfer", "ca"])
def test_partial_groups_cannot_be_committed(kind):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source)["csv"]

    def remove_leg(rows):
        group_field = "transfer_group_id" if kind == "transfer" else "ca_group_id"
        remove = next(r for r in rows if r[group_field])
        rows.remove(remove)

    session = upload(target, edit_csv(data, remove_leg))
    assert preview(target, session)["blockers"][0]["code"] == "INCOMPLETE_OR_INVALID_GROUP"
    assert commit(target, session).status_code == 409
    assert target.svc.read_interchange_movements() == []


def test_transfer_failure_resumes_forward_and_corporate_batch_is_atomic():
    source, target = environment(), environment()
    add_groups(source)
    transfers = export(source, scope="filtered", txn_type="TRANSFER_OUT")
    session = upload(target, transfers["csv"].encode())
    target.portfolio.fail_create_id = "mvt_source_91"
    result = commit(target, session)
    assert result.status_code == 409
    prefix = target.svc.read_interchange_movements()
    assert [m["id"] for m in prefix] == ["mvt_source_90"]
    assert len(target.svc.read_interchange_group_identities()) == 1
    target.portfolio.fail_create_id = None
    assert commit(target, session).json()["committed_count"] == 2
    assert target.svc.get_movement("mvt_source_90", "acct_a") == prefix[0]
    assert export(target)["count"] == 2

    target = environment()
    ca = export(source, scope="filtered", txn_type="DIVIDEND")
    session = upload(target, ca["csv"].encode())
    target.portfolio.fail_create_id = parse_movements(ca["csv"].encode())[1]["id"]
    # A Cosmos batch raises as a unit: no success/partial import is reported.
    assert commit(target, session).status_code == 409
    assert target.svc.read_interchange_movements() == []


def test_storage_failure_is_not_a_successful_empty_export():
    env = environment()
    env.portfolio.fail_query = True
    response = env.client.get("/api/portfolio/movements/export")
    assert response.status_code == 503
    assert "csv" not in response.json()


@pytest.mark.parametrize("value", ["", "0", "0.000", "1.234", "-12.345678901234567890123456789"])
def test_null_zero_and_signed_financial_values_not_spreadsheet_escaped(value):
    source, target = environment(), environment()
    source.portfolio.create_item(movement(
        1, net={"currency": "USD", "amount": value or None, "eur_amount": value or None},
        notes="'literal apostrophe",
    ))
    data = export(source)["csv"]
    session = upload(target, data.encode())
    assert commit(target, session).status_code == 200
    restored = target.svc.read_interchange_movements()[0]
    assert restored["net"].get("amount") == (value or None)
    assert restored["notes"] == "'literal apostrophe"
    if value.startswith("-"):
        assert f";{value};" in data and f";'{value};" not in data


@pytest.mark.parametrize("index", [90, 91])
def test_transfer_lost_response_is_read_back_before_reporting_success_or_resuming(index):
    source, target = environment(), environment()
    add_groups(source)
    session = upload(target, export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"].encode())
    target.portfolio.lose_response_id = f"mvt_source_{index}"
    result = commit(target, session)
    if index == 90:
        assert result.status_code == 409
        assert [m["id"] for m in target.svc.read_interchange_movements()] == ["mvt_source_90"]
        target.portfolio.lose_response_id = None
        assert commit(target, session).json()["committed_count"] == 2
    else:
        assert result.status_code == 200
        assert len(target.svc.read_interchange_movements()) == 2


def test_failed_import_reservation_exposes_different_content_before_any_write():
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]
    first = upload(target, data.encode())
    target.portfolio.fail_create_id = "mvt_source_91"
    assert commit(target, first).status_code == 409
    changed = edit_csv(data, lambda rows: rows[0].update(notes="different content"))
    second = upload(target, changed)
    assert any(b["code"] == "SOURCE_ID_CONFLICT" for b in preview(target, second)["blockers"])
    assert commit(target, second).status_code == 409
    assert [m["id"] for m in target.svc.read_interchange_movements()] == ["mvt_source_90"]


@pytest.mark.parametrize("kind", ["transfer", "ca"])
def test_interleaved_commits_reserve_group_members_before_cross_partition_writes(monkeypatch, kind):
    source, target = environment(), environment()
    add_groups(source)
    data = export(
        source, scope="filtered", txn_type="TRANSFER_OUT" if kind == "transfer" else "DIVIDEND",
    )["csv"]
    first = upload(target, data.encode())

    def replace_members(rows):
        for row in rows:
            row["source_movement_id"] += "_new"
            for field in ("transfer_peer_id", "paired_movement_id"):
                if row[field]:
                    row[field] += "_new"

    second = upload(target, edit_csv(data, replace_members))
    assert preview(target, first)["blockers"] == []
    assert preview(target, second)["blockers"] == []
    original = CosmosPortfolioService.reserve_interchange_identities
    interleaved = []

    def reserve_after_other_commit(self, movements):
        if not interleaved:
            interleaved.append(None)
            # First commit has finished its live validation, but not reserved.
            # Let the second finish its own validation and commit first.
            interleaved[0] = commit(target, second)
        return original(self, movements)

    monkeypatch.setattr(CosmosPortfolioService, "reserve_interchange_identities", reserve_after_other_commit)
    loser = commit(target, first)
    assert interleaved[0].status_code == 200
    assert loser.status_code == 409, loser.text
    assert loser.json()["blockers"][0]["code"] == "GROUP_ID_CONFLICT"
    stored = target.svc.read_interchange_movements()
    assert len(stored) == 2 and all(m["id"].endswith("_new") for m in stored)
    assert export(target)["count"] == 2
    assert commit(target, second).json() == interleaved[0].json()


@pytest.mark.parametrize("failure", ["claim_write", "member_claim", "claim_response", "leg_write"])
def test_group_reservation_survives_partial_failure_and_only_exact_members_can_resume(monkeypatch, failure):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]
    first = upload(target, data.encode())
    create = target.portfolio.create_item
    failed = []

    def fail_after_group_claim(body):
        target_type = (
            "movement_interchange_group_identity" if failure == "claim_response"
            else "movement_interchange_identity" if failure in {"claim_write", "member_claim"} else "ledger_txn"
        )
        if not failed and body["doc_type"] == target_type and (
            failure != "member_claim" or body.get("source_movement_id") == "mvt_source_91"
        ):
            failed.append(True)
            if failure == "claim_response":
                create(body)
            raise RuntimeError("injected claim/leg failure")
        return create(body)

    monkeypatch.setattr(target.portfolio, "create_item", fail_after_group_claim)
    assert commit(target, first).status_code in {409, 503}
    assert target.svc.read_interchange_movements() == []
    assert len(target.svc.read_interchange_group_identities()) == 1
    if failure == "member_claim":
        assert set(target.svc.read_interchange_identities()) == {"mvt_source_90"}

    def replace_members(rows):
        for row in rows:
            row["source_movement_id"] += "_other"
            row["transfer_peer_id"] += "_other"

    second = upload(target, edit_csv(data, replace_members))
    assert preview(target, second)["blockers"][0]["code"] == "GROUP_ID_CONFLICT"
    assert commit(target, second).status_code == 409
    assert commit(target, first).json()["committed_count"] == 2


def test_concurrent_identical_retry_cannot_have_its_confirmed_legs_compensated(monkeypatch):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]
    first, second = upload(target, data.encode()), upload(target, data.encode())
    create = target.portfolio.create_item
    retried = []

    def retry_after_first_leg(body):
        if body["id"] == "mvt_source_91" and not retried:
            retried.append(None)
            prefix = target.svc.get_movement("mvt_source_90", "acct_a")
            retried[0] = commit(target, second)
            assert target.svc.get_movement("mvt_source_90", "acct_a") == prefix
            raise RuntimeError("first request failed after the other request committed")
        return create(body)

    monkeypatch.setattr(target.portfolio, "create_item", retry_after_first_leg)
    result = commit(target, first)
    assert retried[0].status_code == 200, retried[0].text
    assert result.status_code == 200, result.text
    assert export(target)["count"] == 2
    assert commit(target, first).json() == result.json()


def test_unchanged_group_retry_skips_without_overwriting_ledger_or_reservations():
    source, target = environment(), environment()
    add_groups(source)
    data = export(source)["csv"]
    first = upload(target, data.encode())
    assert commit(target, first).status_code == 200
    original = deepcopy(target.portfolio.docs)
    second = upload(target, edit_csv(data, lambda rows: rows.reverse()))
    assert preview(target, second)["movements"] == []
    response = commit(target, second)
    assert response.status_code == 200
    assert response.json()["committed_count"] == 0
    assert response.json()["skipped_count"] == 4
    assert target.portfolio.docs == original


@pytest.mark.parametrize("correction", [
    {"correction_status": "SUPERSEDED"},
    {"correction_status": "VOIDED"},
    {"deleted_at": "2026-10-01"},
])
def test_group_reservation_never_authorizes_overwriting_corrected_or_deleted_legs(correction):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]
    first = upload(target, data.encode())
    assert commit(target, first).status_code == 200
    target.portfolio.docs["acct_b", "mvt_source_91"].update(correction)
    before = deepcopy(target.portfolio.docs)
    second = upload(target, data.encode())
    assert any(b["code"] == "SOURCE_ID_CONFLICT" for b in preview(target, second)["blockers"])
    assert commit(target, second).status_code == 409
    assert target.portfolio.docs == before


def test_group_identity_namespaces_separate_transfer_and_corporate_actions():
    source, target = environment(), environment()
    add_groups(source)

    def reuse_text_id(rows):
        for row in rows:
            if row["ca_group_id"]:
                row["ca_group_id"] = "trf_source"

    session = upload(target, edit_csv(export(source)["csv"], reuse_text_id))
    assert preview(target, session)["blockers"] == []
    assert commit(target, session).json()["committed_count"] == 4
    assert set(target.svc.read_interchange_group_identities()) == {
        ("transfer", "trf_source"), ("ca", "trf_source"),
    }


@pytest.mark.parametrize("changes", [
    {"transfer_cost_basis_eur": ""},
    {"transfer_cost_basis_eur": "", "transfer_cost_basis_derived_eur": "0"},
    {"transfer_cost_basis_eur": "-1"},
    {"transfer_cost_basis_overridden": "false"},
    {"transfer_cost_basis_overridden": ""},
    {"transfer_cost_basis_derived_eur": "-1"},
    {"cost_basis_status": "INCOMPLETE"},
    {"cost_basis_status": "ZERO_COST"},
    {"transfer_pair_id": "contradictory_group"},
    {"paired_movement_id": "contradictory_peer"},
])
def test_transfer_unknown_or_contradictory_basis_is_blocked_in_preview_and_commit(changes):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]

    def change_both(rows):
        for row in rows:
            row.update(changes)

    session = upload(target, edit_csv(data, change_both))
    assert preview(target, session)["blockers"][0]["code"] == "INCOMPLETE_OR_INVALID_GROUP"
    response = commit(target, session)
    assert response.status_code == 409
    assert target.svc.read_interchange_movements() == []
    assert target.svc.read_interchange_group_identities() == {}


@pytest.mark.parametrize("changes", [
    {"transfer_cost_basis_eur": ""},
    {"transfer_cost_basis_overridden": "true"},
])
def test_transfer_one_leg_missing_basis_or_disagreeing_override_is_blocked(changes):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]

    def contradict_one_leg(rows):
        for row in rows:
            row.update(
                transfer_cost_basis_eur="0", transfer_cost_basis_derived_eur="0",
                transfer_cost_basis_overridden="false",
            )
        rows[0].update(changes)

    session = upload(target, edit_csv(data, contradict_one_leg))
    assert preview(target, session)["blockers"][0]["code"] == "INCOMPLETE_OR_INVALID_GROUP"
    assert commit(target, session).status_code == 409
    assert target.svc.read_interchange_movements() == []


@pytest.mark.parametrize("basis", ["0", "0.000", "42.1234567890123"])
def test_transfer_explicit_effective_basis_is_preserved_in_destination_holdings(basis):
    source, target = environment(), environment()
    add_groups(source)
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")["csv"]

    def set_basis(rows):
        for row in rows:
            row.update(
                transfer_cost_basis_eur=basis, transfer_cost_basis_derived_eur=basis,
                transfer_cost_basis_overridden="false",
            )

    session = upload(target, edit_csv(data, set_basis))
    assert preview(target, session)["blockers"] == []
    assert commit(target, session).status_code == 200
    inc = target.svc.get_movement("mvt_source_91", "acct_b")
    assert inc["transfer_cost_basis_eur"] == basis
    holdings = target.client.get("/api/portfolio/holdings", params={"account_id": "acct_b"})
    assert holdings.status_code == 200, holdings.text
    holding = holdings.json()["holdings"][0]
    assert holding["cost_basis_status"] == "COMPLETE"
    assert Decimal(holding["remaining_cost_basis_eur"]) == Decimal(basis).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )
    assert not any(w["type"] == "INCOMPLETE_COST_BASIS" for w in holding["warnings"])


def test_fee_and_withholding_economics_roundtrip_without_recomputing_or_fx_conflation():
    source, target = environment(), environment()
    for index, txn_type, expected_native, expected_eur in (
        (1, "BUY", "102.50", "92.25"),
        (2, "SELL", "97.50", "87.75"),
        (3, "DIVIDEND", "82.50", "74.25"),
    ):
        source.portfolio.create_item(movement(
            index, txn_type=txn_type,
            gross={"amount": "100", "currency": "USD", "eur_amount": "90"},
            fees={"total": "2.50", "currency": "USD", "total_eur": "2.25"},
            net={"amount": expected_native, "currency": "USD", "eur_amount": expected_eur},
            withholding={
                "source": {"amount": "15", "currency": "USD", "amount_eur": "13.50"},
                "destination": None,
            } if txn_type == "DIVIDEND" else None,
        ))
    session = upload(target, export(source)["csv"].encode())
    assert commit(target, session).json()["committed_count"] == 3
    for original in source.svc.read_interchange_movements():
        restored = target.svc.get_movement(original["id"], original["account_id"])
        for field in ("gross", "fees", "net"):
            assert restored[field] == original[field]
        assert fingerprint(restored) == fingerprint(original)


def test_incomplete_scrip_cost_and_independent_yahoo_fmv_preserved():
    from src.portfolio.models import normalize_share_fmv

    source, target = environment(), environment()
    for native, eur, expected in (("100", None, "INCOMPLETE"), ("0", "0", "ZERO_COST")):
        result = source.svc.create_corporate_action({
            "account_id": "acct_a", "security_id": source.security_id,
            "event_type": "SCRIP_DIVIDEND", "payment_date": "2026-09-20",
            "legs": [{
                "leg_type": "SHARE_ACQUISITION", "quantity": "2",
                "gross": {"amount": native, "currency": "USD", "eur_amount": eur},
            }],
        })
        stored = result["movements"][0]
        assert stored["cost_basis_status"] == expected
        stored["share_fmv"] = normalize_share_fmv({
            "valuation_date": "2026-09-20", "currency": "USD",
            "price_per_share": "50", "source": "YAHOO_OPEN",
            "fx": {"rate": "0.9", "source": "ECB", "date": "2026-09-18"},
            "provenance": {
                "provider": "yfinance", "provider_symbol": "AAA", "price_field": "OPEN",
                "requested_date": "2026-09-20", "market_session_date": "2026-09-18",
                "fetched_at": "2026-09-21T00:00:00Z",
                "script_version": "dividend-buy-fmv-v1",
                "run_id": "5b2b9479-997b-4157-9da2-69f04f8011de",
            },
        }, quantity="2", trade_date="2026-09-20", allow_yahoo=True, persisted=True)
        source.portfolio.replace_item(stored["id"], stored)
    data = export(source)
    session = upload(target, data["csv"].encode())
    assert preview(target, session)["blockers"] == []
    assert commit(target, session).json()["committed_count"] == 2
    for original in source.svc.read_interchange_movements():
        restored = target.svc.get_movement(original["id"], "acct_a")
        assert fingerprint(restored) == fingerprint(original)
        assert restored["share_fmv"] == original["share_fmv"]
        if original["cost_basis_status"] == "INCOMPLETE":
            assert restored["gross"].get("eur_amount") is None


def test_consolidation_group_retains_cost_basis_and_leg_meaning():
    source, target = environment(), environment()
    result = source.svc.create_corporate_action({
        "account_id": "acct_a", "security_id": source.security_id,
        "event_type": "SHARE_CONSOLIDATION", "payment_date": "2026-09-20",
        "legs": [
            {"leg_type": "CONSOLIDATION_OUT", "quantity": "10", "gross": {"amount": "0", "currency": "EUR", "eur_amount": "0"}},
            {
                "leg_type": "CONSOLIDATION_IN", "quantity": "1",
                "gross": {"amount": "0", "currency": "EUR", "eur_amount": "0"},
                "transfer_cost_basis_eur": "123.456789012345",
            },
        ],
    })
    data = export(source, scope="filtered", txn_type="TRANSFER_OUT")
    assert data["matched_count"] == 1 and data["linked_added_count"] == 1
    session = upload(target, data["csv"].encode())
    assert commit(target, session).json()["committed_count"] == 2
    for original in result["movements"]:
        restored = target.svc.get_movement(original["id"], "acct_a")
        assert restored["txn_type"] == original["txn_type"]
        assert fingerprint(restored) == fingerprint(original)


def test_resolved_option_reference_and_contract_precision_validated():
    source, target = environment(), environment()
    source.portfolio.create_item(movement(
        option_position_id="pos_exact", option_link_kind="OPEN_SELL",
        option_type="call", option_strike="100.123456789012345678901",
        option_expiration="2027-01-15", txn_type="CALL_SELL", quantity="0",
    ))
    target.symbols.create_item({
        "id": "config_AAA", "symbol": "AAA", "security_id": target.security_id,
        "doc_type": "symbol_config", "positions": [{
            "position_id": "pos_exact", "type": "call", "strike": "100.123456789012345678901",
            "expiration": "2027-01-15", "account_id": "acct_a",
        }],
    })
    data = export(source)["csv"]
    session = upload(target, data.encode())
    assert preview(target, session)["blockers"] == []
    # A nearby strike must not collapse to the same binary float.
    config = target.symbols.docs["AAA", "config_AAA"]
    config["positions"][0]["strike"] = "100.123456789012345678902"
    assert preview(target, session)["blockers"][0]["code"] == "UNRESOLVED_POSITION"
    assert commit(target, session).status_code == 409
    config["positions"][0]["strike"] = "100.123456789012345678901"
    assert commit(target, session).status_code == 200
    restored = target.svc.get_movement("mvt_source_1", "acct_a")
    assert restored["option_position_id"] == "pos_exact"


@pytest.mark.parametrize("value", ["1,234", "1.000,01", "NaN", "Infinity", "1e-8", "true"])
def test_canonical_decimals_never_pass_through_legacy_locale_parser(value):
    env = environment()
    env.portfolio.create_item(movement())
    edited = edit_csv(export(env)["csv"], lambda rows: rows[0].update(quantity=value))
    response = env.client.post("/api/import/sessions", files={"file": ("bad.csv", edited)})
    assert response.status_code == 400
    assert "plain decimal" in response.json()["detail"]


def test_ambiguous_source_ids_and_unknown_financial_fields_fail_export_instead_of_losing_data():
    env = environment()
    env.portfolio.create_item(movement())
    env.portfolio.create_item(movement(account_id="acct_b"))
    response = env.client.get("/api/portfolio/movements/export")
    assert response.status_code == 400 and "csv" not in response.json()
    env.portfolio.delete_item("mvt_source_1", "acct_b")
    env.portfolio.docs["acct_a", "mvt_source_1"]["fx"]["unrecognized_provenance"] = "must not disappear"
    response = env.client.get("/api/portfolio/movements/export")
    assert response.status_code == 400
    assert "unsupported financial field" in response.json()["detail"]


def test_request_receipt_preserves_original_result_after_session_response_save_failure():
    source, target = environment(), environment()
    source.portfolio.create_item(movement())
    session = upload(target, export(source)["csv"].encode())
    target.sessions.fail_replace_once_id = session
    assert commit(target, session).status_code == 503
    response = commit(target, session)
    assert response.status_code == 200
    assert response.json()["committed_count"] == 1
    assert response.json()["skipped_count"] == 0
    assert commit(target, session).json() == response.json()
    assert len(target.svc.read_interchange_movements()) == 1


def test_export_normalizes_stored_exponents_without_rounding_or_legacy_locale_ambiguity():
    source, target = environment(), environment()
    source.portfolio.create_item(movement(
        quantity="1.234E-3",
        gross={"currency": "USD", "amount": "1.234E+30", "eur_amount": "0E-9"},
    ))
    data = export(source)["csv"]
    session = upload(target, data.encode())
    assert commit(target, session).status_code == 200
    restored = target.svc.read_interchange_movements()[0]
    assert restored["quantity"] == "0.001234"
    assert restored["gross"]["amount"] == "1234000000000000000000000000000"
    assert restored["gross"]["eur_amount"] == "0.000000000"


def test_large_full_export_reimports_through_chunked_sessions_without_document_truncation():
    from src.portfolio.import_service import ImportService

    source, target = environment(), environment()
    for index in range(1_400):
        source.portfolio.create_item(movement(index, notes="Long source notes. " * 70))
    data = export(source)
    assert data["count"] == 1_400
    importer = ImportService(target.svc, CosmosSecuritiesService(target.symbols))
    # In-memory service boundary avoids framework multipart disk spooling.
    session = importer.create_session(data["csv"].encode())["session_id"]
    stored_session = target.svc.get_session(session)
    assert len(stored_session["canonical_chunk_ids"]) > 1
    assert "canonical_movements" not in stored_session
    assert len(json.dumps(parse_movements(data["csv"].encode())).encode()) > 2_000_000
    assert len(preview(target, session)["movements"]) == 1_400

    broken = importer.create_session(data["csv"].encode())["session_id"]
    chunk_id = target.svc.get_session(broken)["canonical_chunk_ids"][0]
    target.sessions.delete_item(chunk_id, broken)
    assert target.client.post(f"/api/import/sessions/{broken}/preview").status_code == 503
    assert commit(target, broken).status_code == 503
    assert target.svc.read_interchange_movements() == []

    result = commit(target, session)
    assert result.status_code == 200, result.text
    assert result.json()["committed_count"] == 1_400
    assert len(target.svc.read_interchange_movements()) == 1_400
    assert "canonical_movements" not in target.svc.get_session(session)


def test_symbol_enrollment_failure_is_nonblocking_and_replay_stable_after_ledger_success():
    source, target = environment(), environment()
    source.portfolio.create_item(movement())
    target.symbols.fail_create_id = "config_AAA"
    session = upload(target, export(source)["csv"].encode())
    result = commit(target, session)
    assert result.status_code == 200
    assert result.json()["committed_count"] == 1
    assert result.json()["enrollment_warnings"]
    assert len(target.svc.read_interchange_movements()) == 1
    assert commit(target, session).json() == result.json()
