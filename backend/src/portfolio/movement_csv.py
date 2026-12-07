"""Versioned, decimal-exact movement interchange (not a portfolio backup)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

FORMAT = "movements_v1"
VERSION = "1"
TXN_TYPES = {
    "BUY", "SELL", "DIVIDEND", "TRANSFER_IN", "TRANSFER_OUT",
    "CALL_SELL", "CALL_BUY", "PUT_SELL", "PUT_BUY",
}

# Deliberately flat and explicit: no opaque document/JSON cells or audit history.
TEXT_FIELDS = (
    "account_id", "security_id", "ticker", "trade_date", "settlement_date", "notes",
    "cost_basis_status", "import_source",
    "gross.currency", "fees.currency", "net.currency",
    "withholding.source.country", "withholding.source.currency",
    "withholding.destination.country", "withholding.destination.currency",
    "fx.rate_source", "fx.date", "fx.source",
    "option_position_id", "option_link_kind", "option_type", "option_expiration",
    "option_symbol", "option_close_date",
    "transfer_group_id", "transfer_peer_id", "transfer_pair_id", "paired_movement_id",
    "transfer_source_account_id", "transfer_dest_account_id",
    "source_account_id", "destination_account_id", "transfer_reason",
    "transfer_fee.currency",
    "ca_group_id", "ca_leg_type", "ca_event_type",
    "share_fmv.valuation_date", "share_fmv.currency", "share_fmv.source",
    "share_fmv.confidence", "share_fmv.reference",
    "share_fmv.fx.date", "share_fmv.fx.source",
    "share_fmv.provenance.reference", "share_fmv.provenance.provider",
    "share_fmv.provenance.provider_symbol", "share_fmv.provenance.price_field",
    "share_fmv.provenance.requested_date", "share_fmv.provenance.market_session_date",
    "share_fmv.provenance.fetched_at", "share_fmv.provenance.script_version",
    "share_fmv.provenance.run_id",
)
DECIMAL_FIELDS = (
    "quantity", "gross.amount", "gross.eur_amount", "fees.total", "fees.total_eur",
    "net.amount", "net.eur_amount",
    "withholding.source.amount", "withholding.source.amount_eur",
    "withholding.source.rate_pct", "withholding.destination.amount",
    "withholding.destination.amount_eur", "withholding.destination.rate_pct",
    "fx.rate", "option_strike",
    "transfer_cost_basis_derived_eur", "transfer_cost_basis_eur",
    "transfer_fee.amount", "transfer_fee.eur_amount",
    "transfer_fee.total", "transfer_fee.total_eur",
    "share_fmv.amount", "share_fmv.eur_amount", "share_fmv.price_per_share",
    "share_fmv.price_per_share_eur", "share_fmv.fx.rate",
)
BOOL_FIELDS = ("transfer_cost_basis_overridden",)
INT_FIELDS = ("ca_group_seq",)
VALUE_FIELDS = ("txn_type", *TEXT_FIELDS, *DECIMAL_FIELDS, *BOOL_FIELDS, *INT_FIELDS)
HEADERS = ("movements_version", "source_movement_id", "linked_group_size", *VALUE_FIELDS)
_DECIMAL_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")


def get_path(doc: dict, path: str) -> Any:
    value: Any = doc
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def set_path(doc: dict, path: str, value: Any) -> None:
    keys = path.split(".")
    for key in keys[:-1]:
        doc = doc.setdefault(key, {})
    doc[keys[-1]] = value


def exact_decimal(value: Any) -> str:
    text = str(value)
    # Stored Decimals can use exponent notation; the interchange never does.
    if not isinstance(value, (str, bool)):
        text = format(Decimal(text), "f")
    if len(text) > 160 or not _DECIMAL_RE.fullmatch(text):
        raise ValueError(f"Expected a finite plain decimal, got {text!r}")
    return text


def stored_decimal(value: Any) -> str:
    """Render existing numeric storage exactly, including legacy exponent forms."""
    try:
        if isinstance(value, bool) or len(str(value)) > 200:
            raise ValueError("Invalid stored decimal")
        amount = Decimal(str(value))
        if not amount.is_finite() or abs(amount.as_tuple().exponent) > 150 or amount.adjusted() > 150:
            raise ValueError("Stored decimal is nonfinite or too large")
        return exact_decimal(format(amount, "f"))
    except InvalidOperation as exc:
        raise ValueError("Invalid stored decimal") from exc


def _text_encode(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    # Escape text only, reversibly. In particular, never escape financial signs.
    if not text or text.startswith("'") or text.lstrip().startswith(("=", "+", "-", "@")) or text[0].isspace():
        return "'" + text
    return text


def _text_decode(text: str) -> str | None:
    if not text:
        return None
    return text.removeprefix("'")


def group_key(doc: dict) -> tuple[str, str] | None:
    if doc.get("ca_group_id"):
        return "ca", doc["ca_group_id"]
    if doc.get("transfer_group_id") or doc.get("transfer_pair_id"):
        return "transfer", doc.get("transfer_group_id") or doc["transfer_pair_id"]
    return None


def is_active(doc: dict) -> bool:
    return (
        doc.get("doc_type") == "ledger_txn"
        and "deleted_at" not in doc
        and doc.get("correction_status", "ACTIVE") == "ACTIVE"
        and doc.get("txn_type") in TXN_TYPES
    )


def fingerprint(doc: dict) -> str:
    """Content identity excludes row position, display names, and runtime/audit fields."""
    values = {}
    for key in VALUE_FIELDS:
        value = get_path(doc, key)
        if key in DECIMAL_FIELDS and value == "":
            value = None
        if value is not None and key in DECIMAL_FIELDS:
            # Decimal equality without context-dependent normalize()/rounding.
            value = stored_decimal(value)
            value = value.rstrip("0").rstrip(".") if "." in value else value
            if value == "-0":
                value = "0"
        values[key] = value
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def group_manifest(members: list[dict]) -> list[list[str]]:
    """Immutable membership and content, independent of file order/session."""
    return sorted([[m["id"], fingerprint(m)] for m in members])


def export_movements(movements: list[dict], *, filters: dict | None = None) -> dict:
    """Apply UI membership, then close linked groups, over ONE complete server read."""
    filters = filters or {}
    rows = [m for m in movements if is_active(m)]
    source_ids = [m.get("id") for m in rows]
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("Ambiguous source movement IDs across accounts; export cannot silently merge them")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for movement in rows:
        key = group_key(movement)
        if key:
            groups[key].append(movement)

    def matches(m: dict) -> bool:
        for field in ("account_id", "security_id", "option_position_id"):
            if filters.get(field) and m.get(field) != filters[field]:
                return False
        txn_type = filters.get("txn_type")
        if txn_type and m.get("txn_type") != txn_type and not (
                txn_type == "DIVIDEND" and m.get("txn_type") == "BUY"
                and m.get("ca_leg_type") == "SHARE_ACQUISITION"
                and m.get("ca_event_type") in {"SCRIP_DIVIDEND", "DIVIDEND_WITH_SCRIP"}
        ):
            return False
        if filters.get("date_from") and m.get("trade_date", "") < filters["date_from"]:
            return False
        if filters.get("date_to") and m.get("trade_date", "") > filters["date_to"]:
            return False
        query = str(filters.get("symbol_query") or "").strip().upper()
        return not query or any(
            query in str(m.get(field) or "").upper()
            for field in ("security_id", "ticker", "company_name")
        )

    selected = {m["id"]: m for m in rows if matches(m)}
    matched_count = len(selected)
    completed_groups = []
    for key, members in groups.items():
        if any(m["id"] in selected for m in members):
            added = [m for m in members if m["id"] not in selected]
            if added:
                completed_groups.append({"kind": key[0], "id": key[1], "added_count": len(added)})
                selected.update({m["id"]: m for m in added})
    result = sorted(selected.values(), key=lambda m: (m.get("trade_date", ""), m["id"]))
    validate_groups(result)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=HEADERS, delimiter=";", lineterminator="\r\n")
    writer.writeheader()
    for movement in result:
        validate_movement(movement)
        # A new financial/provenance field must be added to the versioned schema,
        # never silently dropped by an older exporter.
        def check_fields(value: Any, path: str, movement_id: str = movement["id"]) -> None:
            if isinstance(value, dict):
                for child, child_value in value.items():
                    check_fields(child_value, f"{path}.{child}", movement_id)
            elif value is not None and path not in VALUE_FIELDS:
                raise ValueError(f"{movement_id}: unsupported financial field {path}")

        for root in ("gross", "fees", "net", "withholding", "fx", "share_fmv", "transfer_fee"):
            if movement.get(root) is not None:
                check_fields(movement[root], root)
        row = {
            "movements_version": VERSION,
            "source_movement_id": _text_encode(movement["id"]),
            "linked_group_size": len(groups[group_key(movement)]) if group_key(movement) else "",
        }
        for key in VALUE_FIELDS:
            value = get_path(movement, key)
            if value is None or (key in DECIMAL_FIELDS and value == ""):
                row[key] = ""
            elif key in DECIMAL_FIELDS:
                row[key] = stored_decimal(value)
            elif key in BOOL_FIELDS:
                if not isinstance(value, bool):
                    raise ValueError(f"{movement['id']}: {key} must be boolean")
                row[key] = "true" if value else "false"
            elif key in INT_FIELDS:
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise ValueError(f"{movement['id']}: {key} must be a positive integer")
                row[key] = str(value)
            else:
                row[key] = _text_encode(value)
        writer.writerow(row)
    return {
        "filename": "movements-v1.csv",
        "csv": "\ufeff" + output.getvalue(),
        "count": len(result),
        "matched_count": matched_count,
        "linked_added_count": len(result) - matched_count,
        "completed_groups": completed_groups,
        "scope": "ACTIVE movements only; excludes SUPERSEDED, VOIDED and deleted history.",
    }


def parse_movements(content: bytes) -> list[dict]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Movements v1 requires UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=";", strict=True)
    if tuple(reader.fieldnames or ()) != HEADERS:
        raise ValueError("Invalid Movements v1 header (fixed semicolon-separated columns required)")
    movements = []
    try:
        for index, row in enumerate(reader, 1):
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Row {index}: wrong column count")
            if row["movements_version"] != VERSION:
                raise ValueError(f"Row {index}: unsupported Movements version")
            movement = {
                "id": _text_decode(row["source_movement_id"]),
                "doc_type": "ledger_txn", "correction_status": "ACTIVE",
                "source_row_index": index,
            }
            for key in VALUE_FIELDS:
                value: Any = row[key]
                if not value:
                    continue
                if key in DECIMAL_FIELDS:
                    value = exact_decimal(value)
                elif key in BOOL_FIELDS:
                    if value not in {"true", "false"}:
                        raise ValueError(f"Row {index}: {key} must be true or false")
                    value = value == "true"
                elif key in INT_FIELDS:
                    if not value.isdigit() or int(value) < 1:
                        raise ValueError(f"Row {index}: {key} must be a positive integer")
                    value = int(value)
                else:
                    value = _text_decode(value)
                set_path(movement, key, value)
            if row["linked_group_size"]:
                if not row["linked_group_size"].isdigit() or int(row["linked_group_size"]) < 1:
                    raise ValueError(f"Row {index}: invalid linked_group_size")
                movement["_csv_group_size"] = int(row["linked_group_size"])
            if group_key(movement) and "_csv_group_size" not in movement:
                raise ValueError(f"Row {index}: grouped movements require linked_group_size")
            validate_movement(movement)
            movements.append(movement)
    except csv.Error as exc:
        raise ValueError(f"Invalid Movements v1 CSV: {exc}") from exc
    if not movements:
        raise ValueError("No movements in CSV")
    ids = [m["id"] for m in movements]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate source_movement_id in CSV")
    return movements


def validate_movement(m: dict) -> None:
    for key in ("id", "account_id", "security_id", "trade_date", "txn_type"):
        if not isinstance(m.get(key), str) or not m[key].strip():
            raise ValueError(f"Row {m.get('source_row_index', '?')}: {key} is required")
    if any(c in m["id"] for c in "/\\?#") or len(m["id"]) > 255:
        raise ValueError("Invalid source_movement_id")
    if m["txn_type"] not in TXN_TYPES:
        raise ValueError(f"{m['id']}: unsupported txn_type")
    if m.get("ca_group_id") and (m.get("transfer_group_id") or m.get("transfer_pair_id")):
        raise ValueError(f"{m['id']}: movement cannot belong to two different group kinds")
    if m.get("cost_basis_status") not in {None, "COMPLETE", "INCOMPLETE", "ZERO_COST"}:
        raise ValueError(f"{m['id']}: unsupported cost_basis_status")
    if m.get("option_link_kind") not in {None, "OPEN_SELL", "CLOSE_BUY", "ASSIGNMENT_STOCK"}:
        raise ValueError(f"{m['id']}: unsupported option_link_kind")
    if m.get("option_type") not in {None, "call", "put"}:
        raise ValueError(f"{m['id']}: option_type must be call or put")
    if m.get("option_strike") is not None and Decimal(m["option_strike"]) <= 0:
        raise ValueError(f"{m['id']}: option_strike must be positive")
    if get_path(m, "fx.rate") is not None and Decimal(m["fx"]["rate"]) <= 0:
        raise ValueError(f"{m['id']}: FX rate must be positive")
    for key in ("trade_date", "settlement_date", "option_expiration", "option_close_date", "fx.date"):
        value = get_path(m, key)
        if value and date.fromisoformat(value).isoformat() != value:
            raise ValueError(f"{m['id']}: {key} must be YYYY-MM-DD")
    if m["txn_type"] != "DIVIDEND" and m.get("quantity") is None:
        raise ValueError(f"{m['id']}: quantity is required")
    if m.get("quantity") is not None and Decimal(m["quantity"]) < 0:
        raise ValueError(f"{m['id']}: quantity must be nonnegative")
    for block in ("gross", "fees", "net"):
        if not isinstance(m.get(block), dict) or not m[block].get("currency"):
            raise ValueError(f"{m['id']}: {block}.currency is required")
    if m.get("txn_type", "").startswith(("CALL_", "PUT_")):
        if Decimal(m["quantity"]) != 0:
            raise ValueError(f"{m['id']}: option movement quantity must be zero")
        expected = "call" if m["txn_type"].startswith("CALL_") else "put"
        if m.get("option_type") and m["option_type"] != expected:
            raise ValueError(f"{m['id']}: option_type conflicts with txn_type")
    if m["txn_type"].startswith("TRANSFER_") and not group_key(m):
        raise ValueError(f"{m['id']}: transfer requires its complete linked group")
    if m.get("ca_leg_type") and not m.get("ca_group_id"):
        raise ValueError(f"{m['id']}: corporate-action leg requires ca_group_id")
    if m.get("share_fmv") is not None:
        from .models import normalize_share_fmv
        if m.get("ca_leg_type") != "SHARE_ACQUISITION" or m.get("ca_event_type") not in {
            "SCRIP_DIVIDEND", "DIVIDEND_WITH_SCRIP",
        }:
            raise ValueError(f"{m['id']}: share_fmv is not applicable")
        normalize_share_fmv(
            m["share_fmv"], quantity=m.get("quantity"), trade_date=m["trade_date"],
            allow_yahoo=True, persisted=True,
        )


def validate_groups(movements: list[dict]) -> None:
    from .cosmos_portfolio import (
        _CA_LEG_TXN_TYPE,
        _CA_REQUIRED_LEGS,
        _normalize_share_acquisition_cost,
    )

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for movement in movements:
        key = group_key(movement)
        if key:
            groups[key].append(movement)
    for key, members in groups.items():
        for m in members:
            if m.get("_csv_group_size", len(members)) != len(members):
                raise ValueError(f"Group {key[1]} is incomplete: include all {m['_csv_group_size']} linked movements")
        if key[0] == "transfer":
            if len(members) != 2 or {m["txn_type"] for m in members} != {"TRANSFER_IN", "TRANSFER_OUT"}:
                raise ValueError(f"Transfer {key[1]} requires exactly one IN and one OUT")
            out = next(m for m in members if m["txn_type"] == "TRANSFER_OUT")
            inc = next(m for m in members if m["txn_type"] == "TRANSFER_IN")
            if out["account_id"] == inc["account_id"]:
                raise ValueError(f"Transfer {key[1]} source and destination must differ")
            if Decimal(out["quantity"]) <= 0:
                raise ValueError(f"Transfer {key[1]} quantity must be positive")
            for m, peer in ((out, inc), (inc, out)):
                for field in ("transfer_group_id", "transfer_pair_id"):
                    if m.get(field) and m[field] != key[1]:
                        raise ValueError(f"Transfer {key[1]} has conflicting group aliases")
                for field in ("transfer_peer_id", "paired_movement_id"):
                    if m.get(field) and m[field] != peer["id"]:
                        raise ValueError(f"Transfer {key[1]} has conflicting peer aliases")
                if (m.get("transfer_peer_id") or m.get("paired_movement_id")) != peer["id"]:
                    raise ValueError(f"Transfer {key[1]} has an unresolved peer")
                if m.get("transfer_source_account_id", out["account_id"]) != out["account_id"] or m.get(
                    "transfer_dest_account_id", inc["account_id"]
                ) != inc["account_id"]:
                    raise ValueError(f"Transfer {key[1]} has conflicting account references")
                if m.get("source_account_id", out["account_id"]) != out["account_id"] or m.get(
                    "destination_account_id", inc["account_id"]
                ) != inc["account_id"]:
                    raise ValueError(f"Transfer {key[1]} has conflicting account aliases")
                # Holdings consumes the effective field, not the derived audit
                # value or cost_basis_status. Never turn unknown into zero.
                effective = m.get("transfer_cost_basis_eur")
                if effective in (None, ""):
                    raise ValueError(f"Transfer {key[1]} requires explicit transfer_cost_basis_eur")
                effective = Decimal(str(effective))
                if not effective.is_finite() or effective < 0:
                    raise ValueError(f"Transfer {key[1]} effective cost basis must be finite and nonnegative")
                derived = m.get("transfer_cost_basis_derived_eur")
                if derived is not None:
                    derived = Decimal(str(derived))
                    if not derived.is_finite() or derived < 0:
                        raise ValueError(f"Transfer {key[1]} derived cost basis must be finite and nonnegative")
                    if derived != effective and m.get("transfer_cost_basis_overridden") is not True:
                        raise ValueError(f"Transfer {key[1]} different effective basis requires an explicit override")
                if m.get("cost_basis_status") == "INCOMPLETE" or (
                    m.get("cost_basis_status") == "ZERO_COST" and effective != 0
                ):
                    raise ValueError(f"Transfer {key[1]} cost_basis_status contradicts its effective basis")
            for field in (
                "security_id", "trade_date", "quantity", "transfer_cost_basis_eur",
                "transfer_cost_basis_derived_eur", "transfer_cost_basis_overridden",
            ):
                left, right = out.get(field), inc.get(field)
                if field in DECIMAL_FIELDS and left is not None and right is not None:
                    left, right = Decimal(left), Decimal(right)
                if left != right:
                    raise ValueError(f"Transfer {key[1]} has inconsistent {field}")
        else:
            event = members[0].get("ca_event_type")
            if event not in _CA_REQUIRED_LEGS:
                raise ValueError(f"Group {key[1]} has unsupported corporate-action event")
            if any(
                (m.get("account_id"), m.get("security_id"), m.get("ca_event_type"))
                != (members[0]["account_id"], members[0]["security_id"], event)
                for m in members
            ):
                raise ValueError(f"Group {key[1]} has inconsistent identity")
            leg_types = {m.get("ca_leg_type") for m in members}
            if not _CA_REQUIRED_LEGS[event] <= leg_types:
                raise ValueError(f"Group {key[1]} is missing required legs")
            seqs = [m.get("ca_group_seq") for m in members]
            if None in seqs or len(set(seqs)) != len(seqs):
                raise ValueError(f"Group {key[1]} requires unique leg sequences")
            for m in members:
                if _CA_LEG_TXN_TYPE.get(m.get("ca_leg_type")) != m["txn_type"]:
                    raise ValueError(f"Group {key[1]} has invalid leg/type")
                if m.get("ca_leg_type") == "SHARE_ACQUISITION":
                    if Decimal(m["quantity"]) <= 0:
                        raise ValueError(f"Group {key[1]} share acquisition quantity must be positive")
                    _, _, status = _normalize_share_acquisition_cost(m)
                    if m.get("cost_basis_status") != status:
                        raise ValueError(f"Group {key[1]} has inconsistent share acquisition cost basis")
                if m.get("ca_leg_type") == "CONSOLIDATION_IN" and m.get("transfer_cost_basis_eur") is None:
                    raise ValueError(f"Group {key[1]} requires consolidation cost basis")
