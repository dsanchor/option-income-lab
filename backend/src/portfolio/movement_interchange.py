"""Canonical import preview/commit, isolated from the legacy positional importers."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .movement_csv import (
    fingerprint,
    group_key,
    group_manifest,
    is_active,
    validate_groups,
)
from .symbol_config_sync import ensure_symbol_config

logger = logging.getLogger(__name__)


class MovementImportConflict(ValueError):
    def __init__(self, blockers: list[dict]) -> None:
        self.blockers = blockers
        super().__init__("Import blocked: resolve the preview conflicts/references, then preview again.")


def _position_blockers(rows: list[dict], symbols_container: Any) -> list[dict]:
    linked = [m for m in rows if m.get("option_position_id")]
    if not linked:
        return []
    positions: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    if symbols_container is not None:
        docs = symbols_container.query_items(
            query="SELECT * FROM c WHERE IS_DEFINED(c.positions)",
            enable_cross_partition_query=True,
        )
        for doc in docs:
            stored_positions = doc.get("positions")
            if not isinstance(stored_positions, list):
                continue
            for position in stored_positions:
                if isinstance(position, dict) and isinstance(position.get("position_id"), str):
                    positions[position["position_id"]].append((doc, position))
    blockers = []
    for m in linked:
        candidates = positions.get(m["option_position_id"], [])
        valid = len(candidates) == 1
        if valid:
            doc, p = candidates[0]
            valid = (
                not p.get("is_paper", False)
                and p.get("type") in {"call", "put"}
                and (doc.get("security_id") == m["security_id"] or (
                    not doc.get("security_id") and doc.get("symbol") == m.get("ticker")
                ))
            )
            try:
                strike = Decimal(str(p.get("strike")))
                expiry = p.get("expiration")
                valid = valid and strike.is_finite() and strike > 0 and date.fromisoformat(expiry).isoformat() == expiry
            except (InvalidOperation, ValueError, TypeError):
                valid = False
            if m["txn_type"].startswith(("CALL_", "PUT_")):
                valid = valid and p.get("type") == ("call" if m["txn_type"].startswith("CALL_") else "put")
            for field, pfield in (("option_type", "type"), ("option_expiration", "expiration")):
                if m.get(field) and m[field] != p.get(pfield):
                    valid = False
            if m.get("option_strike") is not None:
                try:
                    valid = valid and Decimal(m["option_strike"]) == Decimal(str(p.get("strike")))
                except (InvalidOperation, ValueError, TypeError):
                    valid = False
            source = p.get("source") if isinstance(p.get("source"), dict) else {}
            p_account = p.get("account_id") or source.get("account_id")
            if p_account and p_account != m["account_id"]:
                valid = False
        if not valid:
            blockers.append({
                "id": m["id"], "code": "UNRESOLVED_POSITION",
                "message": f"Position {m['option_position_id']} is missing, ambiguous or incompatible. "
                "Movement CSV does not restore position chains; restore/resolve the reference first.",
            })
    return blockers


def build_preview(doc: dict, portfolio_svc: Any, securities_svc: Any) -> dict:
    rows = deepcopy(portfolio_svc.load_interchange_rows(doc))
    blockers = []
    try:
        validate_groups(rows)
    except ValueError as exc:
        blockers.append({"code": "INCOMPLETE_OR_INVALID_GROUP", "message": str(exc)})
    accounts = {
        m[field] for m in rows for field in (
            "account_id", "source_account_id", "destination_account_id",
            "transfer_source_account_id", "transfer_dest_account_id",
        ) if m.get(field)
    } - {"_unassigned"}
    for account_id in sorted(accounts):
        account = portfolio_svc.get_account(account_id)
        if account is None or account.get("deleted_at"):
            blockers.append({
                "code": "UNRESOLVED_ACCOUNT",
                "message": f"Account {account_id} is unavailable. Create/restore it before retrying preview.",
            })
    for security_id in sorted({m["security_id"] for m in rows}):
        security = securities_svc.get_security(security_id)
        if security is None:
            blockers.append({
                "code": "UNRESOLVED_SECURITY",
                "message": f"Security {security_id} is unavailable. Create/restore it before retrying preview.",
            })
        elif any(
            m.get("ticker") and m["ticker"] != security.get("ticker")
            for m in rows if m["security_id"] == security_id
        ):
            blockers.append({
                "code": "INCOMPATIBLE_SECURITY",
                "message": f"Source ticker conflicts with security {security_id}; resolve the instrument reference.",
            })
        if security:
            for movement in rows:
                if movement["security_id"] == security_id:
                    movement["company_name"] = security.get("company_name", "")
    blockers.extend(_position_blockers(rows, securities_svc.container))

    # A strict cross-account read includes tombstones: a source ID may never
    # silently overwrite a different account, a correction, or a void.
    existing_rows = portfolio_svc.read_interchange_movements(active_only=False)
    identities = portfolio_svc.read_interchange_identities()
    group_identities = portfolio_svc.read_interchange_group_identities()
    by_id: dict[str, list[dict]] = defaultdict(list)
    for existing in existing_rows:
        by_id[existing["id"]].append(existing)
    skipped = []
    new = []
    warnings = []
    economic_rows = [
        m for m in existing_rows if is_active(m)
    ]

    def economic_key(m: dict) -> tuple:
        return (
            m.get("account_id"), m.get("security_id"), m.get("txn_type"), m.get("trade_date"),
            Decimal(str(m.get("quantity") or "0")),
            Decimal(str((m.get("gross") or {}).get("eur_amount") or "0")),
        )

    economics: dict[tuple, str] = {economic_key(m): m["id"] for m in economic_rows}
    for movement in rows:
        reserved_hash = identities.get(movement["id"])
        if reserved_hash and reserved_hash != fingerprint(movement):
            blockers.append({
                "id": movement["id"], "code": "SOURCE_ID_CONFLICT",
                "message": f"Source {movement['id']} is reserved by a different import payload.",
            })
        existing = by_id.get(movement["id"], [])
        if existing:
            identical = len(existing) == 1 and is_active(existing[0]) and fingerprint(existing[0]) == fingerprint(movement)
            if identical:
                skipped.append({
                    "company": movement.get("ticker") or movement["security_id"],
                    "reason": f"IDENTICAL_SOURCE_ID: {movement['id']}", "row_count": 1,
                })
            else:
                blockers.append({
                    "id": movement["id"], "code": "SOURCE_ID_CONFLICT",
                    "message": f"Source movement {movement['id']} already exists with different content "
                    "or is superseded/voided. No overwrite is permitted.",
                })
            continue
        key = economic_key(movement)
        if key in economics:
            warning = {
                "type": "PROBABLE_DUPLICATE",
                "message": f"{movement['id']} resembles {economics[key]}; distinct source IDs are preserved.",
                "existing_movement_id": economics[key],
                "row_index": movement["source_row_index"],
            }
            warnings.append(warning)
            movement.setdefault("warnings", []).append(warning)
        economics[key] = movement["id"]
        new.append(movement)

    # Only an exact durable manifest authorizes resuming a partial group.
    existing_groups = {group_key(m) for m in existing_rows} - {None}
    for key in {group_key(m) for m in rows} - {None}:
        members = [m for m in rows if group_key(m) == key]
        reserved = group_identities.get(key)
        if reserved is not None and reserved != group_manifest(members):
            blockers.append({
                "code": "GROUP_ID_CONFLICT", "id": key[1],
                "message": f"Group {key[1]} is reserved with different members or content.",
            })
        if key not in existing_groups:
            continue
        source_members = {m["id"] for m in members}
        target_members = {m["id"] for m in existing_rows if group_key(m) == key}
        if source_members != target_members and not (
            reserved == group_manifest(members) and target_members < source_members
        ):
            blockers.append({
                "code": "GROUP_ID_CONFLICT", "id": key[1],
                "message": f"Group {key[1]} has different source and destination member sets.",
            })
    return {"movements": new, "warnings": warnings, "skipped": skipped, "blockers": blockers}


def commit(doc: dict, portfolio_svc: Any, securities_svc: Any) -> dict:
    source_rows = portfolio_svc.load_interchange_rows(doc)
    request_hash = hashlib.sha256(json.dumps(sorted(
        (m["id"], fingerprint(m)) for m in source_rows
    )).encode()).hexdigest()
    receipt = portfolio_svc.get_interchange_receipt(doc["session_id"])
    if receipt and receipt.get("request_hash") != request_hash:
        raise MovementImportConflict([{
            "code": "REQUEST_ID_CONFLICT", "message": "Import session content changed after commit was requested.",
        }])
    if receipt and receipt["state"] == "COMMITTED":
        return receipt["result"]
    # Revalidate live identities and references: the preview is not write authority.
    preview = build_preview(
        {**doc, "canonical_movements": source_rows}, portfolio_svc, securities_svc,
    )
    if preview["blockers"]:
        raise MovementImportConflict(preview["blockers"])
    if receipt is None:
        receipt = portfolio_svc.create_interchange_receipt(doc["session_id"], request_hash, {
            "session_id": doc["session_id"], "state": "COMMITTED",
            "committed_count": len(preview["movements"]), "skipped_count": len(preview["skipped"]),
        })
    if receipt["request_hash"] != request_hash:
        raise MovementImportConflict([{
            "code": "REQUEST_ID_CONFLICT", "message": "Import session content changed concurrently.",
        }])
    units: dict[tuple, list[dict]] = defaultdict(list)
    new_by_id = {m["id"]: m for m in preview["movements"]}
    new_groups = {group_key(m) for m in preview["movements"]} - {None}
    for movement in source_rows:
        if movement["id"] not in new_by_id and group_key(movement) not in new_groups:
            continue
        movement = new_by_id.get(movement["id"], movement)
        key = group_key(movement) or ("movement", movement["id"])
        stored = {k: v for k, v in movement.items() if not k.startswith("_csv_")}
        stored.setdefault("created_at", portfolio_svc._now())
        stored["updated_at"] = portfolio_svc._now()
        units[key].append(stored)
    portfolio_svc.reserve_interchange_identities(source_rows)
    for members in units.values():
        portfolio_svc.create_interchange_group(members)
    for requested in source_rows:
        stored = portfolio_svc.get_movement(requested["id"], requested["account_id"])
        if stored is None or not is_active(stored) or fingerprint(stored) != fingerprint(requested):
            raise MovementImportConflict([{
                "id": requested["id"], "code": "POSTFLIGHT_CONFLICT",
                "message": "Ledger changed during commit; success cannot be confirmed. Retry the identical request.",
            }])
    result = receipt["result"]
    enrolled = []
    enrollment_warnings = []
    for security_id in sorted({m["security_id"] for m in preview["movements"]}):
        try:
            ensure_symbol_config(securities_svc.container, security_id, source="import_commit")
            enrolled.append(security_id)
        except Exception as exc:
            logger.warning(
                "Canonical import enrollment failed for %s: %s", security_id, exc, exc_info=True,
            )
            enrollment_warnings.append(f"{security_id}: {exc}")
    result["enrolled_security_ids"] = enrolled
    if enrollment_warnings:
        result["enrollment_warnings"] = enrollment_warnings
    portfolio_svc.complete_interchange_receipt(receipt)
    doc["state"] = "COMMITTED"
    doc["canonical_commit_result"] = result
    portfolio_svc.update_session(doc)
    return result
