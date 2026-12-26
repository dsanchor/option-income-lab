"""CosmosDB service layer for Option Income Lab.

Provides all database operations: symbol config CRUD, watchlist queries,
position management, activity/alert write and read, and dashboard queries.

Uses a single container ("symbols") with partition key /symbol and a hybrid
document model (symbol_config, activity, alert doc types).
"""

from azure.core import MatchConditions
from azure.cosmos import CosmosClient, PartitionKey
from azure.cosmos.exceptions import (
    CosmosHttpResponseError,
    CosmosResourceNotFoundError,
)
from typing import Callable, Optional
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import copy
import logging

logger = logging.getLogger(__name__)


def is_watchlist_paused(sym_doc: dict, today: str | None = None) -> bool:
    """Return True when a symbol's watchlist pause is active through today."""
    pause = sym_doc.get("watchlist_pause") or {}
    until = pause.get("until")
    if not until:
        return False
    today = today or datetime.now().strftime("%Y-%m-%d")
    return str(until) >= today


class CosmosDBService:
    """Service layer for CosmosDB operations."""

    def __init__(self, endpoint: str, key: str,
                 database_name: str = "stock-options-manager") -> None:
        self.client = CosmosClient(endpoint, credential=key)
        self.database = self.client.get_database_client(database_name)
        self.container = self.database.get_container_client("symbols")

        # Telemetry container — best-effort; never blocks if missing
        try:
            self.telemetry_container = self.database.get_container_client(
                "telemetry"
            )
            # Probe to confirm the container exists
            self.telemetry_container.read()
        except Exception:
            logger.warning(
                "Telemetry container not found — telemetry writes disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.telemetry_container = None

        # Settings container — best-effort; never blocks if missing
        try:
            self.settings_container = self.database.get_container_client(
                "settings"
            )
            # Probe to confirm the container exists
            self.settings_container.read()
        except Exception:
            logger.warning(
                "Settings container not found — settings persistence disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.settings_container = None

        # DGI Screener container — best-effort; never blocks if missing
        try:
            self.dgi_screener_container = self.database.get_container_client(
                "dgi_screener"
            )
            self.dgi_screener_container.read()
        except Exception:
            logger.warning(
                "DGI Screener container not found — DGI screener disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.dgi_screener_container = None

        # Calendar container — best-effort; never blocks if missing
        self._init_calendar_container()

        # Agent traces container — best-effort; never blocks if missing
        try:
            self.agent_traces_container = self.database.get_container_client(
                "agent_traces"
            )
            self.agent_traces_container.read()
        except Exception:
            logger.warning(
                "Agent traces container not found — agent trace logging disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.agent_traces_container = None

        # Portfolio container — best-effort; returns 503 when unavailable
        try:
            self.portfolio_container = self.database.get_container_client(
                "portfolio"
            )
            self.portfolio_container.read()
        except Exception:
            logger.warning(
                "Portfolio container not found — portfolio operations disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.portfolio_container = None

        # Import sessions container — best-effort; returns 503 when unavailable
        try:
            self.import_sessions_container = self.database.get_container_client(
                "import_sessions"
            )
            self.import_sessions_container.read()
        except Exception:
            logger.warning(
                "Import sessions container not found — import sessions disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.import_sessions_container = None

    def _init_calendar_container(self):
        """Try to connect to the calendar container. Safe to call multiple times."""
        try:
            self.calendar_container = self.database.get_container_client(
                "calendar"
            )
            self.calendar_container.read()
        except Exception:
            logger.warning(
                "Calendar container not found — calendar events disabled. "
                "Run scripts/provision_cosmosdb.sh to create it."
            )
            self.calendar_container = None

    # ── Symbol Config CRUD ─────────────────────────────────────────────
    #
    # create_symbol() was removed (danny-single-add-symbol-contract.md §2.7):
    # it bypassed SecurityMaster (no canonical security_id/MIC:TICKER
    # identity) and violated the all-disabled invariant. Symbol config
    # creation is now exclusively via ensure_symbol_config() (called from
    # POST /api/symbols/add), which never accepts caller-supplied
    # watchlist/notification flags at creation time.

    def get_symbol(self, symbol: str) -> Optional[dict]:
        """Get symbol config by ticker."""
        try:
            return self.container.read_item(
                item=f"config_{symbol}",
                partition_key=symbol,
            )
        except CosmosResourceNotFoundError:
            return None

    def list_symbols(self) -> list[dict]:
        """List all symbol configs (cross-partition)."""
        query = "SELECT * FROM c WHERE c.doc_type = 'symbol_config'"
        return list(self.container.query_items(
            query=query,
            enable_cross_partition_query=True,
        ))

    def get_intraday_pulse_documents(self) -> dict:
        docs = self.container.query_items(
            query="SELECT * FROM c WHERE c.doc_type = 'intraday_pulse'",
            enable_cross_partition_query=True,
        )
        return {doc["symbol"]: doc for doc in docs}

    def put_intraday_pulse_document(self, symbol: str, records: dict) -> None:
        self.container.upsert_item({
            "id": f"intraday_pulse_{symbol}",
            "symbol": symbol,
            "doc_type": "intraday_pulse",
            "records": records,
        })

    def delete_intraday_pulse_document(self, symbol: str) -> None:
        try:
            self.container.delete_item(
                item=f"intraday_pulse_{symbol}", partition_key=symbol,
            )
        except CosmosResourceNotFoundError:
            pass

    def update_watchlist(self, symbol: str,
                         covered_call: Optional[bool] = None,
                         cash_secured_put: Optional[bool] = None,
                         buy_tracker: Optional[bool] = None) -> dict:
        """Update watchlist flags for a symbol."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        if covered_call is not None:
            doc["watchlist"]["covered_call"] = covered_call
        if cash_secured_put is not None:
            doc["watchlist"]["cash_secured_put"] = cash_secured_put
        if buy_tracker is not None:
            doc["watchlist"]["buy_tracker"] = buy_tracker
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_symbol_enrichment(self, symbol: str, enrichment: dict) -> dict:
        """Update the enrichment data on a symbol config document."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        doc["enrichment"] = enrichment
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_symbol_pricing_cache(self, symbol: str, pricing_cache: dict) -> dict:
        """Update the pricing_cache field on a symbol config document."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        doc["pricing_cache"] = pricing_cache
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    # ── Enrichment History (Tech Timing / Momentum time-series) ────────

    def record_enrichment_snapshot(
        self,
        symbol: str,
        tech_timing,
        momentum: str,
        retention_days: int = 90,
        today: str | None = None,
    ) -> dict | None:
        """Append a daily tech-timing/momentum snapshot for a symbol.

        Stores a single time-series document per symbol
        (``doc_type == "enrichment_history"``) holding a ``points`` array of
        ``{date, tech_timing, momentum}`` entries.  One point per day: writing
        again on the same day overwrites that day's point.  Points older than
        ``retention_days`` are pruned on every write (rolling window), so no
        Cosmos TTL is required and sibling activity/alert docs are untouched.

        Args:
            symbol: Ticker symbol (partition key).
            tech_timing: Technical timing score (0-100) or None.
            momentum: Momentum label (e.g. "Bullish", "Bearish").
            retention_days: Rolling window length in days (default 90).
            today: Override for the snapshot date (YYYY-MM-DD); defaults to today.

        Returns:
            The upserted document, or None if the input has no usable score.
        """
        if tech_timing is None:
            return None

        day = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        doc_id = f"enrichhist_{symbol}"

        try:
            doc = self.container.read_item(item=doc_id, partition_key=symbol)
        except CosmosResourceNotFoundError:
            doc = {
                "id": doc_id,
                "symbol": symbol,
                "doc_type": "enrichment_history",
                "points": [],
            }

        try:
            score = round(float(tech_timing), 2)
        except (TypeError, ValueError):
            return None

        points = [p for p in doc.get("points", []) if p.get("date") != day]
        points.append({
            "date": day,
            "tech_timing": score,
            "momentum": momentum or "",
        })

        # Prune to the rolling retention window and keep chronological order.
        cutoff = (
            datetime.strptime(day, "%Y-%m-%d")
            - timedelta(days=retention_days)
        ).strftime("%Y-%m-%d")
        points = sorted(
            (p for p in points if p.get("date", "") >= cutoff),
            key=lambda p: p.get("date", ""),
        )

        doc["points"] = points
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.upsert_item(doc)

    def get_enrichment_history(self, symbol: str) -> list[dict]:
        """Return the tech-timing/momentum time-series for a symbol.

        Returns a chronologically ordered list of
        ``{date, tech_timing, momentum}`` points, or an empty list if none.
        """
        doc_id = f"enrichhist_{symbol}"
        try:
            doc = self.container.read_item(item=doc_id, partition_key=symbol)
        except CosmosResourceNotFoundError:
            return []
        return sorted(
            doc.get("points", []),
            key=lambda p: p.get("date", ""),
        )

    def replace_symbol(self, doc: dict) -> dict:
        """Generic replace of a full symbol-partition document.

        Args:
            doc: Full document dict with "id" and partition key fields.

        Returns:
            The updated document from Cosmos.
        """
        return self.container.replace_item(item=doc["id"], body=doc)

    def delete_symbol(self, symbol: str) -> None:
        """Delete a symbol config and ALL associated activities/alerts."""
        try:
            self.container.delete_item(
                item=f"config_{symbol}",
                partition_key=symbol,
            )
        except CosmosResourceNotFoundError:
            pass
        # Delete all activities and alerts in this partition
        query = (
            "SELECT c.id FROM c "
            "WHERE c.symbol = @symbol AND c.doc_type != 'symbol_config'"
        )
        items = list(self.container.query_items(
            query=query,
            parameters=[{"name": "@symbol", "value": symbol}],
            partition_key=symbol,
        ))
        for item in items:
            self.container.delete_item(item=item["id"], partition_key=symbol)

    # ── Watchlist Queries (used by scheduler) ──────────────────────────

    def get_covered_call_symbols(self) -> list[dict]:
        """Get all symbols enabled for covered call watching."""
        today = datetime.now().strftime("%Y-%m-%d")
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'symbol_config' "
            "AND c.watchlist.covered_call = true "
            "AND (NOT IS_DEFINED(c.watchlist_pause) "
            "OR NOT IS_DEFINED(c.watchlist_pause.until) "
            "OR c.watchlist_pause.until < @today)"
        )
        return list(self.container.query_items(
            query=query,
            parameters=[{"name": "@today", "value": today}],
            enable_cross_partition_query=True,
        ))

    def get_cash_secured_put_symbols(self) -> list[dict]:
        """Get all symbols enabled for cash-secured put watching."""
        today = datetime.now().strftime("%Y-%m-%d")
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'symbol_config' "
            "AND c.watchlist.cash_secured_put = true "
            "AND (NOT IS_DEFINED(c.watchlist_pause) "
            "OR NOT IS_DEFINED(c.watchlist_pause.until) "
            "OR c.watchlist_pause.until < @today)"
        )
        return list(self.container.query_items(
            query=query,
            parameters=[{"name": "@today", "value": today}],
            enable_cross_partition_query=True,
        ))

    def get_buy_tracker_symbols(self) -> list[dict]:
        """Get all symbols enabled for buy tracker watching."""
        today = datetime.now().strftime("%Y-%m-%d")
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'symbol_config' "
            "AND c.watchlist.buy_tracker = true "
            "AND (NOT IS_DEFINED(c.watchlist_pause) "
            "OR NOT IS_DEFINED(c.watchlist_pause.until) "
            "OR c.watchlist_pause.until < @today)"
        )
        return list(self.container.query_items(
            query=query,
            parameters=[{"name": "@today", "value": today}],
            enable_cross_partition_query=True,
        ))

    def set_watchlist_pause(self, symbol: str, until: str, scope: list[str]) -> dict:
        """Pause following watchlist agents for a symbol until a date."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        now = datetime.now(timezone.utc).isoformat()
        doc["watchlist_pause"] = {
            "until": until,
            "reason": "earnings",
            "scope": scope,
            "set_at": now,
        }
        doc["updated_at"] = now
        return self.container.replace_item(item=doc["id"], body=doc)

    def clear_watchlist_pause(self, symbol: str) -> dict:
        """Clear a symbol's watchlist pause if present."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        doc.pop("watchlist_pause", None)
        doc["updated_at"] = datetime.now(timezone.utc).isoformat()
        return self.container.replace_item(item=doc["id"], body=doc)

    def get_paused_symbols(self) -> list[dict]:
        """Return symbol configs that currently have a watchlist pause document."""
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'symbol_config' "
            "AND IS_DEFINED(c.watchlist_pause)"
        )
        return list(self.container.query_items(
            query=query,
            enable_cross_partition_query=True,
        ))

    def get_symbols_with_active_positions(self,
                                          position_type: str) -> list[dict]:
        """Get symbol configs that have active positions of a given type.

        Args:
            position_type: "call" or "put"

        Returns:
            List of symbol_config documents with at least one active position
            matching the type. Adds ``_active_positions`` key with the filtered
            list for caller convenience.
        """
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'symbol_config' "
            "AND ARRAY_LENGTH(c.positions) > 0"
        )
        results = list(self.container.query_items(
            query=query,
            enable_cross_partition_query=True,
        ))
        filtered: list[dict] = []
        for doc in results:
            active = [
                p for p in doc.get("positions", [])
                if p["type"] == position_type and p["status"] == "active"
            ]
            if active:
                doc["_active_positions"] = active
                filtered.append(doc)
        return filtered

    # ── Action Plans ────────────────────────────────────────────────────

    def create_plan(self, symbol: str, plan_data: dict) -> dict:
        """Create an action plan for a symbol."""
        if self.get_symbol(symbol) is None:
            raise ValueError(f"Symbol {symbol} not found")

        now = datetime.utcnow().isoformat() + "Z"
        doc = {
            "id": f"plan_{uuid4()}",
            "doc_type": "action_plan",
            "symbol": symbol,
            "title": plan_data.get("title", ""),
            "objective": plan_data.get("objective", ""),
            "plan_type": plan_data.get("plan_type", "other"),
            "status": plan_data.get("status", "planned"),
            "priority": plan_data.get("priority", "medium"),
            "conditions": plan_data.get("conditions", ""),
            "agent_notes": plan_data.get("agent_notes", []),
            "created_at": now,
            "updated_at": now,
        }
        return self.container.create_item(doc)

    def get_plans(self, symbol: str = None, status: str = None) -> list[dict]:
        """List plans. Optional filters by symbol and/or status."""
        conditions = ["c.doc_type = 'action_plan'"]
        parameters: list[dict] = []

        if symbol:
            conditions.append("c.symbol = @symbol")
            parameters.append({"name": "@symbol", "value": symbol})
        if status:
            conditions.append("c.status = @status")
            parameters.append({"name": "@status", "value": status})

        query = f"SELECT * FROM c WHERE {' AND '.join(conditions)}"
        query_kwargs = {
            "query": query,
            "parameters": parameters,
        }
        if symbol:
            query_kwargs["partition_key"] = symbol
        else:
            query_kwargs["enable_cross_partition_query"] = True

        plans = list(self.container.query_items(**query_kwargs))
        plans.sort(key=lambda plan: plan.get("updated_at", ""), reverse=True)
        return plans

    def get_plan(self, symbol: str, plan_id: str) -> Optional[dict]:
        """Get a single plan by ID."""
        try:
            doc = self.container.read_item(item=plan_id, partition_key=symbol)
        except CosmosResourceNotFoundError:
            return None
        if doc.get("doc_type") != "action_plan":
            return None
        return doc

    def update_plan(self, symbol: str, plan_id: str, updates: dict) -> dict:
        """Update plan fields (title, objective, status, etc.)."""
        doc = self.get_plan(symbol, plan_id)
        if doc is None:
            raise ValueError(f"Plan {plan_id} not found")

        immutable_fields = {"id", "doc_type", "symbol", "created_at"}
        for key, value in updates.items():
            if key in immutable_fields:
                continue
            doc[key] = value

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def delete_plan(self, symbol: str, plan_id: str) -> None:
        """Delete a plan."""
        if self.get_plan(symbol, plan_id) is None:
            raise ValueError(f"Plan {plan_id} not found")
        self.container.delete_item(item=plan_id, partition_key=symbol)

    def add_plan_note(self, symbol: str, plan_id: str, note: str,
                      alert_level: str = "none", conditions_met: bool = False,
                      recommended_status_change: str = None) -> dict:
        """Append an agent note to the plan."""
        doc = self.get_plan(symbol, plan_id)
        if doc is None:
            raise ValueError(f"Plan {plan_id} not found")

        timestamp = datetime.utcnow().isoformat() + "Z"
        entry = {
            "timestamp": timestamp,
            "note": note,
            "alert_level": alert_level,
            "conditions_met": conditions_met,
        }
        if recommended_status_change:
            entry["recommended_status_change"] = recommended_status_change
        doc.setdefault("agent_notes", []).append(entry)
        doc["updated_at"] = timestamp
        return self.container.replace_item(item=doc["id"], body=doc)

    # ── Position Management ────────────────────────────────────────────

    @staticmethod
    def _generate_position_id(symbol: str, position_type: str,
                              strike: float, expiration: str) -> str:
        """Generate unique position ID with timestamp to prevent collisions."""
        exp_compact = expiration.replace("-", "")
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        return f"pos_{symbol}_{position_type}_{strike}_{exp_compact}_{timestamp}"

    def add_position(self, symbol: str, position_type: str,
                     strike: float, expiration: str,
                     notes: str = "",
                     source: dict | None = None,
                     is_paper: bool = False,
                     contracts: int = 1) -> dict:
        """Add an open position to a symbol."""
        from src.position_contracts import CURRENT_POSITION_SCHEMA_VERSION

        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        position_id = self._generate_position_id(symbol, position_type, strike, expiration)

        position = {
            "position_id": position_id,
            "type": position_type,
            "strike": strike,
            "expiration": expiration,
            "opened_at": datetime.utcnow().isoformat() + "Z",
            "status": "active",
            "notes": notes,
            "contracts": contracts,
            "position_schema_version": CURRENT_POSITION_SCHEMA_VERSION,
        }
        if is_paper:
            position["is_paper"] = True
        if source is not None:
            position["source"] = source
        doc["positions"].append(position)
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def roll_position(self, symbol: str, old_position_id: str,
                      new_type: str, new_strike: float, new_expiration: str,
                      source: dict | None = None,
                      closing_source: dict | None = None,
                      notes: str = "") -> dict:
        """Roll a position: close old + create new with full traceability."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        # Find and validate old position
        old_pos = None
        for pos in doc.get("positions", []):
            if pos["position_id"] == old_position_id:
                old_pos = pos
                break
        if old_pos is None:
            raise ValueError(f"Position {old_position_id} not found")
        if old_pos.get("status") != "active":
            raise ValueError(f"Position {old_position_id} is not active")

        from src.position_contracts import (
            CURRENT_POSITION_SCHEMA_VERSION,
            resolve_open_contract_count,
        )
        contracts = resolve_open_contract_count(old_pos).contracts

        # Generate new position ID with timestamp for uniqueness
        new_position_id = self._generate_position_id(symbol, new_type, new_strike, new_expiration)

        # Close old position (mark as rolled)
        now = datetime.utcnow().isoformat() + "Z"
        old_pos["status"] = "rolled"
        old_pos["closed_at"] = now
        if closing_source is not None:
            old_pos["closing_source"] = closing_source
        old_pos["rolled_to"] = new_position_id

        # Create new position
        new_pos = {
            "position_id": new_position_id,
            "type": new_type,
            "strike": new_strike,
            "expiration": new_expiration,
            "opened_at": now,
            "status": "active",
            "notes": notes,
            "rolled_from": old_position_id,
            "contracts": contracts,
            "position_schema_version": CURRENT_POSITION_SCHEMA_VERSION,
        }
        if old_pos.get("is_paper") is True:
            new_pos["is_paper"] = True
        if source is not None:
            new_pos["source"] = source
        doc["positions"].append(new_pos)

        doc["updated_at"] = now
        return self.container.replace_item(item=doc["id"], body=doc)

    def close_position(self, symbol: str, position_id: str,
                       close_reason: str = "manual",
                       buyback_cost: float | None = None) -> dict:
        """Mark a position as closed with a reason (expired, assigned, manual)."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        found = False
        for pos in doc.get("positions", []):
            if pos["position_id"] == position_id:
                if pos.get("status") == "closed":
                    # Position is already closed, just return success
                    logger.warning("Position %s is already closed", position_id)
                    return doc
                pos["status"] = "closed"
                pos["closed_at"] = datetime.utcnow().isoformat() + "Z"
                pos["close_reason"] = close_reason
                if buyback_cost is not None:
                    pos["buyback_cost"] = buyback_cost
                found = True
                # Don't break - handle any duplicate IDs if they exist

        if not found:
            raise ValueError(f"Position {position_id} not found")

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_position_notes(self, symbol: str, position_id: str,
                              notes: str) -> dict:
        """Update the notes field on a position."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        found = False
        for pos in doc.get("positions", []):
            if pos["position_id"] == position_id:
                pos["notes"] = notes
                found = True
                break

        if not found:
            raise ValueError(f"Position {position_id} not found")

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_position_premium(self, symbol: str, position_id: str,
                                premium: float) -> dict:
        """Update the premium on a position's source."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        found = False
        for pos in doc.get("positions", []):
            if pos["position_id"] == position_id:
                if "source" not in pos:
                    pos["source"] = {}
                pos["source"]["premium"] = premium
                found = True
                break

        if not found:
            raise ValueError(f"Position {position_id} not found")

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_position_expiration(self, symbol: str, position_id: str,
                                   expiration: str) -> dict:
        """Correct a contract date without creating or relinking positions."""
        from .position_expiration import validate_position_expiration

        expiration = validate_position_expiration(expiration)
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        position = next((p for p in doc.get("positions", [])
                         if p.get("position_id") == position_id), None)
        if position is None:
            raise ValueError(f"Position {position_id} not found")
        if position.get("expiration") == expiration:
            return doc

        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        position["expiration"] = expiration
        position["expiration_corrected_at"] = timestamp
        doc["updated_at"] = timestamp
        # A concurrent close/roll/edit must not be overwritten by this correction.
        return self.container.replace_item(
            item=doc["id"], body=doc, etag=doc["_etag"],
            match_condition=MatchConditions.IfNotModified,
        )

    def update_position_strike(self, symbol: str, position_id: str,
                               strike: float) -> dict:
        """Correct an open option's strike without changing execution history."""
        from .position_expiration import validate_position_strike

        strike = validate_position_strike(strike)
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")
        position = next((p for p in doc.get("positions", [])
                         if p.get("position_id") == position_id), None)
        if position is None:
            raise ValueError(f"Position {position_id} not found")
        if position.get("status") != "active" or position.get("type") not in {"call", "put"}:
            raise ValueError("Only active option positions can have their strike corrected")
        if position.get("strike") == strike:
            return doc

        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        position["strike"] = strike
        position["strike_corrected_at"] = timestamp
        doc["updated_at"] = timestamp
        return self.container.replace_item(
            item=doc["id"], body=doc, etag=doc["_etag"],
            match_condition=MatchConditions.IfNotModified,
        )

    def set_position_paper(self, symbol: str, position_id: str,
                           is_paper: bool) -> dict:
        """Toggle the paper flag on a position."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        found = False
        for pos in doc.get("positions", []):
            if pos["position_id"] == position_id:
                if is_paper:
                    pos["is_paper"] = True
                else:
                    pos.pop("is_paper", None)
                found = True
                break

        if not found:
            raise ValueError(f"Position {position_id} not found")

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def update_position_buyback_cost(self, symbol: str, position_id: str,
                                      buyback_cost: float) -> dict:
        """Correct buyback cost after a roll or manual buyback closure."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        found = False
        for pos in doc.get("positions", []):
            if pos["position_id"] == position_id:
                manually_closed = (
                    pos.get("status") == "closed"
                    and pos.get("close_reason") == "manual"
                )
                if not pos.get("rolled_to") and not manually_closed:
                    raise ValueError(
                        f"Position {position_id} must be rolled or manually closed "
                        "to edit buyback cost"
                    )
                pos["buyback_cost"] = buyback_cost
                found = True
                break

        if not found:
            raise ValueError(f"Position {position_id} not found")

        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        return self.container.replace_item(item=doc["id"], body=doc)

    def delete_position(self, symbol: str, position_id: str) -> dict:
        """Remove a position and all linked activities/alerts from a symbol."""
        doc = self.get_symbol(symbol)
        if doc is None:
            raise ValueError(f"Symbol {symbol} not found")

        doc["positions"] = [
            p for p in doc.get("positions", [])
            if p["position_id"] != position_id
        ]
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"
        result = self.container.replace_item(item=doc["id"], body=doc)

        # Cascade: delete all activities linked to this position
        dec_query = (
            "SELECT c.id FROM c "
            "WHERE c.doc_type = 'activity' AND c.position_id = @position_id"
        )
        activities = list(self.container.query_items(
            query=dec_query,
            parameters=[{"name": "@position_id", "value": position_id}],
            partition_key=symbol,
        ))
        activity_ids = {d["id"] for d in activities}

        # TODO: Remove after migration - cascade delete of alerts
        # In unified schema, alerts are activities with is_alert=true,
        # so this cascade step becomes unnecessary
        if activity_ids:
            id_list = ", ".join(f"'{did}'" for did in activity_ids)
            sig_query = (
                f"SELECT c.id FROM c "
                f"WHERE c.doc_type = 'alert' "
                f"AND c.activity_id IN ({id_list})"
            )
            alerts = list(self.container.query_items(
                query=sig_query,
                parameters=[],
                partition_key=symbol,
            ))
            for alt in alerts:
                self.container.delete_item(
                    item=alt["id"], partition_key=symbol)

        for act in activities:
            self.container.delete_item(item=act["id"], partition_key=symbol)

        logger.info(
            "Cascade-deleted position %s: %d activities, %d alerts removed",
            position_id, len(activities),
            len(alerts) if activity_ids else 0,
        )
        return result

    def delete_activities_by_agent_type(
        self, symbol: str, agent_type: str
    ) -> tuple[int, int]:
        """Cascade-delete all activities (and their alerts) for a given agent type on a symbol."""
        dec_query = (
            "SELECT c.id FROM c "
            "WHERE c.doc_type = 'activity' AND c.agent_type = @agent_type"
        )
        activities = list(self.container.query_items(
            query=dec_query,
            parameters=[{"name": "@agent_type", "value": agent_type}],
            partition_key=symbol,
        ))
        activity_ids = {d["id"] for d in activities}

        sig_count = 0
        # TODO: Remove after migration - cascade delete of alerts
        # In unified schema, alerts are activities with is_alert=true
        if activity_ids:
            id_list = ", ".join(f"'{did}'" for did in activity_ids)
            sig_query = (
                f"SELECT c.id FROM c "
                f"WHERE c.doc_type = 'alert' "
                f"AND c.activity_id IN ({id_list})"
            )
            alerts = list(self.container.query_items(
                query=sig_query,
                parameters=[],
                partition_key=symbol,
            ))
            for alt in alerts:
                self.container.delete_item(
                    item=alt["id"], partition_key=symbol)
            sig_count = len(alerts)

        for act in activities:
            self.container.delete_item(item=act["id"], partition_key=symbol)

        logger.info(
            "Cascade-deleted agent_type '%s' for %s: %d activities, %d alerts removed",
            agent_type, symbol, len(activities), sig_count,
        )
        return len(activities), sig_count

    # ── Position Snapshots ────────────────────────────────────────────

    def write_position_snapshot(self, symbol: str, position_id: str,
                                snapshot_data: dict) -> None:
        """Write a position snapshot document (best-effort, never raises)."""
        if not position_id:
            logger.warning(
                "Skipping position snapshot for %s: missing position_id",
                symbol,
            )
            return

        ts = snapshot_data.get("timestamp") or datetime.utcnow().strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        ts_compact = ts.replace("-", "").replace(":", "").replace("T", "_")[:15]
        doc_id = f"{symbol}_snapshot_{position_id}_{ts_compact}"

        doc = {
            "id": doc_id,
            "symbol": symbol,
            "doc_type": "position_snapshot",
            "position_id": position_id,
            "timestamp": ts,
            **snapshot_data,
        }
        doc["id"] = doc_id
        doc["symbol"] = symbol
        doc["doc_type"] = "position_snapshot"
        doc["position_id"] = position_id
        doc["timestamp"] = ts

        try:
            self.container.create_item(doc)
        except Exception as exc:
            logger.warning(
                "Position snapshot write failed for %s/%s: %s",
                symbol, position_id, exc,
            )

    def get_position_snapshots(self, symbol: str, position_id: str,
                               limit: int = 100) -> list:
        """Get recent position snapshots for a single position, newest first."""
        doc = self.get_symbol(symbol) or {}
        position = next((p for p in doc.get("positions", [])
                         if p.get("position_id") == position_id), {})
        parameters = [{"name": "@position_id", "value": position_id}]
        correction_filter = ""
        corrected_at = max(
            position.get("expiration_corrected_at") or "",
            position.get("strike_corrected_at") or "",
        )
        if corrected_at:
            # Filter before TOP so old observations cannot crowd out fresh data.
            correction_filter = (
                "AND c.timestamp > @corrected_at AND c.expiration = @expiration "
            )
            parameters.extend([
                {"name": "@corrected_at", "value": corrected_at},
                {"name": "@expiration", "value": position["expiration"]},
            ])
            if position.get("strike_corrected_at"):
                correction_filter += "AND c.strike = @strike "
                parameters.append({"name": "@strike", "value": position["strike"]})
        query = (
            f"SELECT TOP {int(limit)} * FROM c "
            "WHERE c.doc_type = 'position_snapshot' AND c.position_id = @position_id "
            f"{correction_filter}"
            "ORDER BY c.timestamp DESC"
        )
        snapshots = list(self.container.query_items(
            query=query,
            parameters=parameters,
            partition_key=symbol,
        ))
        from .position_expiration import monitoring_after_expiration_correction

        return [snapshot for snapshot in snapshots
                if monitoring_after_expiration_correction(position, snapshot)]

    def update_snapshot_dps(self, symbol: str, position_id: str,
                            dps_score: int, dps_status: Optional[str] = None,
                            dps_score_smoothed: Optional[float] = None,
                            dps_status_debounced: Optional[str] = None,
                            dps_gap_cross_detected: Optional[bool] = None,
                            dps_gap_distance: Optional[float] = None,
                            dps_gap_distance_trend: Optional[str] = None,
                            dps_gap_cross_date: Optional[str] = None,
                            dps_gap_warning: Optional[bool] = None,
                            expected_expiration: str | None = None,
                            expected_timestamp: str | None = None) -> None:
        """Update the most recent snapshot with DPS fields (best-effort)."""
        try:
            snaps = self.get_position_snapshots(symbol, position_id, limit=1)
            if not snaps:
                return
            doc = snaps[0]
            if expected_expiration and doc.get("expiration") != expected_expiration:
                return
            if expected_timestamp and doc.get("timestamp") != expected_timestamp:
                return
            doc["dps_score"] = dps_score
            if dps_status is not None:
                doc["dps_status"] = dps_status
            if dps_score_smoothed is not None:
                doc["dps_score_smoothed"] = dps_score_smoothed
            if dps_status_debounced is not None:
                doc["dps_status_debounced"] = dps_status_debounced
            if dps_gap_cross_detected is not None:
                doc["dps_gap_cross_detected"] = dps_gap_cross_detected
            if dps_gap_distance is not None:
                doc["dps_gap_distance"] = dps_gap_distance
            if dps_gap_distance_trend is not None:
                doc["dps_gap_distance_trend"] = dps_gap_distance_trend
            if dps_gap_cross_date is not None:
                doc["dps_gap_cross_date"] = dps_gap_cross_date
            if dps_gap_warning is not None:
                doc["dps_gap_warning"] = dps_gap_warning
            self.container.replace_item(item=doc["id"], body=doc)
        except Exception as exc:
            logger.warning(
                "DPS score update failed for %s/%s: %s",
                symbol, position_id, exc,
            )

    # ── Price Forecast (deterministic volatility cone) ─────────────────
    # One document per prediction: doc_id = "{symbol}_forecast_{created_date}".
    # Partition key is the symbol. Retention is enforced in code (no Cosmos TTL)
    # via prune_price_forecasts, matching the enrichment_history pattern.

    def write_price_forecast(self, symbol: str, forecast: dict) -> Optional[dict]:
        """Upsert a price-forecast document for a symbol/creation-date.

        Re-running on the same ``created_date`` overwrites that day's prediction.

        Args:
            symbol: Ticker symbol (partition key).
            forecast: Full forecast doc. Must contain ``created_date``
                (YYYY-MM-DD). Typically also ``start_date``, ``end_date``,
                ``price_at_creation``, ``hv``, ``bias``, ``horizons``, ``flags``,
                ``snapshots``, ``endpoints``, ``status``.

        Returns:
            The upserted document, or None if ``created_date`` is missing.
        """
        created_date = forecast.get("created_date")
        if not created_date:
            logger.warning("Skipping price forecast for %s: missing created_date", symbol)
            return None

        doc = dict(forecast)
        doc["id"] = f"{symbol}_forecast_{created_date}"
        doc["symbol"] = symbol
        doc["doc_type"] = "price_forecast"
        doc.setdefault("status", "open")
        doc.setdefault("snapshots", [])
        doc.setdefault("endpoints", {})
        doc["updated_at"] = datetime.utcnow().isoformat() + "Z"

        try:
            return self.container.upsert_item(doc)
        except Exception as exc:
            logger.warning("Price forecast write failed for %s: %s", symbol, exc)
            return None

    def get_open_price_forecasts(self, symbol: str, as_of: str) -> list[dict]:
        """Return forecasts whose snapshot window still includes ``as_of``.

        A forecast is "open" when ``start_date <= as_of <= end_date`` — i.e. the
        daily job should append ``as_of``'s realized price to it. Dates are
        ``YYYY-MM-DD`` strings (lexicographically comparable).
        """
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'price_forecast' "
            "AND c.start_date <= @as_of AND c.end_date >= @as_of "
            "AND (NOT IS_DEFINED(c.status) OR c.status != 'closed')"
        )
        try:
            return list(self.container.query_items(
                query=query,
                parameters=[{"name": "@as_of", "value": as_of}],
                partition_key=symbol,
            ))
        except Exception as exc:
            logger.warning("get_open_price_forecasts failed for %s: %s", symbol, exc)
            return []

    def _query_price_forecasts(self, symbol: str, date_from: str | None = None,
                               date_to: str | None = None,
                               limit: int = 500) -> list[dict]:
        """Query a symbol's forecasts by creation date, newest first.

        Optional ``date_from``/``date_to`` (YYYY-MM-DD) filter on ``created_date``.

        NOTE: the ``symbols`` container's indexing policy may exclude the
        ``created_date`` path, which makes a server-side ``ORDER BY`` fail with
        "The index path corresponding to the specified order-by item is
        excluded." We therefore query without ``ORDER BY`` and sort client-side,
        so the feature works regardless of the container's indexing policy.
        """
        conditions = ["c.doc_type = 'price_forecast'"]
        params: list[dict] = []
        if date_from:
            conditions.append("c.created_date >= @from")
            params.append({"name": "@from", "value": date_from})
        if date_to:
            conditions.append("c.created_date <= @to")
            params.append({"name": "@to", "value": date_to})
        query = f"SELECT * FROM c WHERE {' AND '.join(conditions)}"
        items = list(self.container.query_items(
            query=query,
            parameters=params,
            partition_key=symbol,
        ))
        items.sort(key=lambda d: d.get("created_date", ""), reverse=True)
        return items[: int(limit)]

    def get_price_forecasts(self, symbol: str, date_from: str | None = None,
                            date_to: str | None = None,
                            limit: int = 500) -> list[dict]:
        """Best-effort forecast query retained for background compatibility."""
        try:
            return self._query_price_forecasts(symbol, date_from, date_to, limit)
        except Exception as exc:
            logger.warning("get_price_forecasts failed for %s: %s", symbol, exc)
            return []

    def get_price_forecasts_required(
        self,
        symbol: str,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 500,
    ) -> list[dict]:
        """Return forecasts without converting storage failures into no history."""
        return self._query_price_forecasts(symbol, date_from, date_to, limit)

    def get_price_forecasts_overview_required(
        self, symbols: list[str], date_from: str, date_to: str,
        security_ids_by_symbol: dict[str, list[str]],
    ) -> dict[str, list[dict]]:
        """Bulk-read window history plus latest anchors, including stale ones.

        One allowlisted query loads calibration history. Four workers at most
        independently read each canonical owner's latest and ticker-only legacy
        latest. Single-partition VALUE MAX followed by an exact-date TOP 1 avoids
        both SDK-unsupported cross-partition GROUP BY and an ORDER BY index on
        created_date (excluded by the symbols container's indexing policy).
        No historical documents outside the window are materialized. Storage
        failures propagate to the overview's logged 503, never empty success.
        """
        grouped: dict[str, list[dict]] = {symbol: [] for symbol in symbols}
        if not symbols:
            return grouped
        scopes = []
        for symbol in grouped:
            scopes.append((symbol, None))
            for security_id in sorted(set(security_ids_by_symbol.get(symbol, []))):
                if ":" not in security_id or security_id.split(":", 1)[1] != symbol:
                    raise ValueError("Forecast lookup identity does not match symbol")
                scopes.append((symbol, security_id))

        items = self.container.query_items(
            query=(
                "SELECT * FROM c WHERE c.doc_type = 'price_forecast' "
                "AND ARRAY_CONTAINS(@symbols, c.symbol) "
                "AND c.created_date >= @from AND c.created_date <= @to"
            ),
            parameters=[
                {"name": "@symbols", "value": symbols},
                {"name": "@from", "value": date_from},
                {"name": "@to", "value": date_to},
            ],
            enable_cross_partition_query=True,
        )
        for item in items:
            if item.get("symbol") in grouped:
                grouped[item["symbol"]].append(item)
        def read_latest(scope):
            symbol, security_id = scope
            conditions = (
                "c.doc_type = 'price_forecast' AND c.symbol = @symbol "
                "AND c.created_date <= @to"
            )
            params = [
                {"name": "@symbol", "value": symbol},
                {"name": "@to", "value": date_to},
            ]
            if security_id is None:
                conditions += (
                    " AND (NOT IS_DEFINED(c.security_id) "
                    "OR IS_NULL(c.security_id) OR c.security_id = '')"
                )
            else:
                conditions += " AND c.security_id = @security_id"
                params.append({"name": "@security_id", "value": security_id})
            anchors = list(self.container.query_items(
                query=f"SELECT VALUE MAX(c.created_date) FROM c WHERE {conditions}",
                parameters=params,
                partition_key=symbol,
                enable_scan_in_query=True,
            ))
            latest_date = anchors[0] if anchors else None
            if not isinstance(latest_date, str):
                return symbol, []
            latest = list(self.container.query_items(
                query=(
                    f"SELECT TOP 1 * FROM c WHERE {conditions} "
                    "AND c.created_date = @latest_date"
                ),
                parameters=params + [{"name": "@latest_date", "value": latest_date}],
                partition_key=symbol,
                enable_scan_in_query=True,
            ))
            return symbol, latest

        with ThreadPoolExecutor(max_workers=4) as executor:
            for symbol, latest_items in executor.map(read_latest, scopes):
                grouped[symbol].extend(latest_items)
        for predictions in grouped.values():
            unique = {
                (p.get("id"), p.get("security_id"), p.get("created_date")): p
                for p in predictions
            }
            predictions[:] = unique.values()
            predictions.sort(key=lambda p: p.get("created_date", ""), reverse=True)
        return grouped

    def list_symbols_overview(self, view: str) -> list[dict]:
        """Project only config fields required by an activated Symbols view."""
        fields = [
            "c.symbol", "c.security_id", "c.display_name", "c.exchange",
            "c.watchlist", "c._auto_enrolled", "c.total_shares",
            "c.enrichment", "c.pricing_cache",
        ]
        if view == "options":
            fields.append("c.positions")
        return list(self.container.query_items(
            query=f"SELECT {', '.join(fields)} FROM c WHERE c.doc_type = 'symbol_config'",
            enable_cross_partition_query=True,
        ))

    def get_price_forecast(self, symbol: str, forecast_id: str) -> Optional[dict]:
        """Read a single forecast document by id, or None if missing."""
        try:
            return self.container.read_item(item=forecast_id, partition_key=symbol)
        except CosmosResourceNotFoundError:
            return None

    def prune_price_forecasts(self, symbol: str, cutoff_date: str) -> int:
        """Delete forecasts with ``created_date < cutoff_date`` (code-side TTL).

        Returns the number of documents deleted.
        """
        query = (
            "SELECT c.id FROM c WHERE c.doc_type = 'price_forecast' "
            "AND c.created_date < @cutoff"
        )
        deleted = 0
        try:
            stale = list(self.container.query_items(
                query=query,
                parameters=[{"name": "@cutoff", "value": cutoff_date}],
                partition_key=symbol,
            ))
            for item in stale:
                try:
                    self.container.delete_item(item=item["id"], partition_key=symbol)
                    deleted += 1
                except CosmosResourceNotFoundError:
                    pass
        except Exception as exc:
            logger.warning("prune_price_forecasts failed for %s: %s", symbol, exc)
        return deleted

    # ── Activity / Alert Write ─────────────────────────────────────────
    def write_activity(self, symbol: str, agent_type: str,
                       activity_data: dict,
                       timestamp: str | None = None,
                       ttl_seconds: int | None = None) -> dict:
        """Write a activity document.

        Args:
            symbol: Ticker symbol (partition key).
            agent_type: One of "covered_call", "cash_secured_put",
                "buy_tracker", "open_call_monitor", "open_put_monitor".
            activity_data: Full activity dict from agent output.
            timestamp: Override timestamp (ISO format). Defaults to now.
            ttl_seconds: Optional TTL in seconds for automatic expiry.

        Returns:
            The created CosmosDB document.
        """
        ts = timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_compact = ts.replace("-", "").replace(":", "").replace("T", "_")[:15]

        position_id = activity_data.get("position_id", "")
        id_suffix = f"_{position_id}" if position_id else ""

        doc_id = f"{symbol}_{agent_type}{id_suffix}_{ts_compact}"

        doc: dict = {
            "id": doc_id,
            "symbol": symbol,
            "doc_type": "activity",
            "agent_type": agent_type,
            "timestamp": ts,
            **activity_data,
        }
        # The **activity_data spread above can silently overwrite earlier keys.
        # Reassert all routing/identity fields so LLM-generated dicts never
        # corrupt id, doc_type, symbol, agent_type, or timestamp.
        # NOTE: is_alert is intentionally NOT reasserted — it's a dynamic field
        # computed by agent_runner based on the activity type.
        doc["id"] = doc_id
        doc["timestamp"] = ts
        doc["doc_type"] = "activity"
        doc["symbol"] = symbol
        doc["agent_type"] = agent_type

        if ttl_seconds is not None:
            doc["ttl"] = ttl_seconds

        return self.container.upsert_item(doc)

    def mark_as_alert(self, symbol: str, activity_id: str,
                      alert_data: dict) -> dict:
        """Mark an existing activity as an alert with enrichment data.

        Replaces write_alert() in the unified schema model where alerts
        are not separate documents but activities with is_alert=true.
        """
        act_doc = self.container.read_item(activity_id, partition_key=symbol)
        act_doc["is_alert"] = True
        for key in ("confidence",):
            if key in alert_data:
                act_doc[key] = alert_data[key]
        return self.container.replace_item(item=act_doc["id"], body=act_doc)

    def update_activity_field(self, doc_id: str, symbol: str,
                              field: str, value) -> bool:
        """Update a single field on an existing activity document.

        Reads the document, adds/updates the field, and writes it back.
        Returns True on success, False on failure.
        """
        try:
            doc = self.container.read_item(doc_id, partition_key=symbol)
            doc[field] = value
            self.container.replace_item(item=doc["id"], body=doc)
            return True
        except Exception:
            logger.warning(
                "Failed to update field '%s' on doc %s (symbol=%s)",
                field, doc_id, symbol, exc_info=True,
            )
            return False

    # TODO: Remove after migration - kept for backwards compatibility
    def write_alert(self, symbol: str, agent_type: str,
                     alert_data: dict, activity_id: str,
                     timestamp: str | None = None) -> dict:
        """DEPRECATED: Use mark_as_alert() instead.

        Write a alert document linked to a activity.
        This method is kept temporarily for backwards compatibility during
        the migration to unified schema. Will be removed after migration.
        """
        ts = timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_compact = ts.replace("-", "").replace(":", "").replace("T", "_")[:15]

        doc_id = f"sig_{symbol}_{agent_type}_{ts_compact}"

        doc: dict = {
            "id": doc_id,
            "symbol": symbol,
            "doc_type": "alert",
            "agent_type": agent_type,
            "timestamp": ts,
            "activity_id": activity_id,
            **alert_data,
        }
        doc["id"] = doc_id
        doc["timestamp"] = ts
        doc["doc_type"] = "alert"
        doc["symbol"] = symbol
        doc["agent_type"] = agent_type
        doc["activity_id"] = activity_id

        alert_doc = self.container.create_item(doc)

        try:
            act_doc = self.container.read_item(activity_id,
                                               partition_key=symbol)
            act_doc["is_alert"] = True
            self.container.replace_item(item=act_doc["id"], body=act_doc)
        except Exception:
            pass

        return alert_doc

    # ── Activity / Alert Read (context injection) ──────────────────────

    def get_recent_activities(self, symbol: str, agent_type: str,
                             max_entries: int = 20,
                             position_id: str | None = None,
                             include_alerts: bool = False) -> list[dict]:
        """Get recent activities for a symbol+agent, newest first.

        For position monitors, optionally filter by position_id.
        When include_alerts is False (default), excludes alert entries.
        When True, returns all activities regardless of is_alert flag.
        """
        conditions = [
            "c.doc_type = 'activity'",
            "c.agent_type = @agent_type",
        ]
        if not include_alerts:
            conditions.append(
                "(c.is_alert = false OR NOT IS_DEFINED(c.is_alert))")

        params: list[dict] = [
            {"name": "@agent_type", "value": agent_type},
        ]
        if position_id:
            conditions.append("c.position_id = @position_id")
            params.append({"name": "@position_id", "value": position_id})

        query = (
            f"SELECT TOP @limit * FROM c WHERE {' AND '.join(conditions)} "
            "ORDER BY c.timestamp DESC"
        )
        params.append({"name": "@limit", "value": max_entries})

        return list(self.container.query_items(
            query=query,
            parameters=params,
            partition_key=symbol,
        ))

    def get_recent_alerts(self, symbol: str, agent_type: str,
                           max_entries: int = 10) -> list[dict]:
        """Get recent alerts for a symbol+agent, newest first."""
        query = (
            "SELECT TOP @limit * FROM c "
            "WHERE c.doc_type = 'activity' AND c.is_alert = true "
            "AND c.agent_type = @agent_type "
            "ORDER BY c.timestamp DESC"
        )
        return list(self.container.query_items(
            query=query,
            parameters=[
                {"name": "@agent_type", "value": agent_type},
                {"name": "@limit", "value": max_entries},
            ],
            partition_key=symbol,
        ))

    def delete_activity(self, activity_id: str, symbol: str) -> None:
        """Delete a single activity document by ID."""
        self.container.delete_item(item=activity_id, partition_key=symbol)

    # ── Single-Document Lookups ────────────────────────────────────────

    def get_activity_by_id(self, activity_id: str) -> dict | None:
        """Get a single activity by its document ID (cross-partition)."""
        query = "SELECT * FROM c WHERE c.id = @id AND c.doc_type = 'activity'"
        results = list(self.container.query_items(
            query=query,
            parameters=[{"name": "@id", "value": activity_id}],
            enable_cross_partition_query=True,
        ))
        return results[0] if results else None

    def get_activity_by_run_id(self, run_id: str) -> dict | None:
        """Get a validation activity by its run_id (cross-partition).

        Used by contract validation status polling to retrieve persisted
        validation activities after the in-flight entry is released.

        Args:
            run_id: Unique validation run identifier

        Returns:
            Activity document if found, None otherwise
        """
        query = (
            "SELECT * FROM c WHERE c.doc_type = 'activity' "
            "AND c.run_id = @run_id"
        )
        results = list(self.container.query_items(
            query=query,
            parameters=[{"name": "@run_id", "value": run_id}],
            enable_cross_partition_query=True,
        ))
        return results[0] if results else None

    # ── Dashboard Queries ──────────────────────────────────────────────

    def get_all_alerts(self, agent_type: str | None = None,
                        since: str | None = None,
                        limit: int = 100) -> list[dict]:
        """Get alerts across all symbols (cross-partition query)."""
        conditions = ["c.doc_type = 'activity'", "c.is_alert = true"]
        params: list[dict] = []
        if agent_type:
            conditions.append("c.agent_type = @agent_type")
            params.append({"name": "@agent_type", "value": agent_type})
        if since:
            conditions.append("c.timestamp >= @since")
            params.append({"name": "@since", "value": since})

        query = (
            f"SELECT TOP @limit * FROM c WHERE {' AND '.join(conditions)} "
            "ORDER BY c.timestamp DESC"
        )
        params.append({"name": "@limit", "value": limit})

        return list(self.container.query_items(
            query=query,
            parameters=params,
            enable_cross_partition_query=True,
        ))

    def get_all_activities(self, agent_type: str | None = None,
                          since: str | None = None,
                          limit: int = 100) -> list[dict]:
        """Get activities across all symbols (cross-partition query).

        Returns all activities, including both alerts and non-alerts.
        """
        conditions = ["c.doc_type = 'activity'"]
        params: list[dict] = []
        if agent_type:
            conditions.append("c.agent_type = @agent_type")
            params.append({"name": "@agent_type", "value": agent_type})
        if since:
            conditions.append("c.timestamp >= @since")
            params.append({"name": "@since", "value": since})

        query = (
            f"SELECT TOP @limit * FROM c WHERE {' AND '.join(conditions)} "
            "ORDER BY c.timestamp DESC"
        )
        params.append({"name": "@limit", "value": limit})

        return list(self.container.query_items(
            query=query,
            parameters=params,
            enable_cross_partition_query=True,
        ))

    def get_symbol_activities(self, symbol: str,
                              agent_type: str | None = None,
                              since: str | None = None,
                              limit: int = 50) -> list[dict]:
        """Get activities for a single symbol (partition-scoped query).

        Returns activities for the given symbol, ordered newest first.
        This is a partition-scoped query — all filtering/ordering happens
        within the specified symbol's partition.

        Args:
            symbol: Ticker symbol (partition key).
            agent_type: Optional filter by agent_type.
            since: Optional ISO timestamp filter (>= since).
            limit: Max number of activities to return (default 50).

        Returns:
            List of activity documents ordered by timestamp DESC.
        """
        conditions = ["c.doc_type = 'activity'"]
        params: list[dict] = []

        if agent_type:
            conditions.append("c.agent_type = @agent_type")
            params.append({"name": "@agent_type", "value": agent_type})
        if since:
            conditions.append("c.timestamp >= @since")
            params.append({"name": "@since", "value": since})

        query = (
            f"SELECT TOP @limit * FROM c "
            f"WHERE {' AND '.join(conditions)} "
            f"ORDER BY c.timestamp DESC"
        )
        params.append({"name": "@limit", "value": limit})

        return list(self.container.query_items(
            query=query,
            parameters=params,
            partition_key=symbol,
        ))

    def count_alerts_by_symbol(self, agent_type: str,
                                since: str | None = None) -> dict[str, int]:
        """Count alerts per symbol for dashboard aggregation."""
        conditions = ["c.doc_type = 'activity'", "c.is_alert = true",
                      "c.agent_type = @agent_type"]
        params: list[dict] = [{"name": "@agent_type", "value": agent_type}]
        if since:
            conditions.append("c.timestamp >= @since")
            params.append({"name": "@since", "value": since})

        query = (
            f"SELECT c.symbol, COUNT(1) as count FROM c "
            f"WHERE {' AND '.join(conditions)} GROUP BY c.symbol"
        )
        results = list(self.container.query_items(
            query=query,
            parameters=params,
            enable_cross_partition_query=True,
        ))
        return {r["symbol"]: r["count"] for r in results}

    def get_recent_activities_by_symbol(self, limit_per_symbol: int = 3,
                                        since: str | None = None) -> dict[str, list[dict]]:
        """Get N most recent activities per agent_type per symbol (cross-partition query).

        Fetches up to `limit_per_symbol` activities for EACH active agent_type within
        each symbol. This ensures all agent types (covered_call, cash_secured_put,
        buy_tracker, open_call_monitor, open_put_monitor) are represented in the
        summary data,
        even when one type has more recent activity than others.

        Args:
            limit_per_symbol: Number of activities to retrieve per agent_type per symbol (default: 3)
            since: Optional ISO-8601 UTC timestamp (``YYYY-MM-DDTHH:MM:SSZ``). When
                provided, only activities with ``timestamp >= since`` are returned, so
                stale analyses (e.g. from days ago) are excluded. ISO-8601 UTC strings
                sort lexicographically, so a string comparison is calendar-correct.

        Returns:
            Dictionary mapping symbol -> list of activity documents (newest first).
            Each symbol may have up to (limit_per_symbol × number_of_active_agent_types) activities.
            Excludes alerts (is_alert=true).
        """
        symbols_query = "SELECT DISTINCT c.symbol FROM c WHERE c.doc_type = 'symbol_config'"
        symbols = list(self.container.query_items(
            query=symbols_query,
            enable_cross_partition_query=True,
        ))

        # Known agent types to query
        agent_types = ["covered_call", "cash_secured_put", "buy_tracker", "open_call_monitor", "open_put_monitor"]

        result = {}
        for sym_doc in symbols:
            symbol = sym_doc["symbol"]
            all_activities = []

            # Query each agent_type separately to ensure representation
            for agent_type in agent_types:
                where = [
                    "c.doc_type = 'activity'",
                    "c.agent_type = @agent_type",
                    "(c.is_alert = false OR NOT IS_DEFINED(c.is_alert))",
                ]
                params = [
                    {"name": "@limit", "value": limit_per_symbol},
                    {"name": "@agent_type", "value": agent_type},
                ]
                if since:
                    where.append("c.timestamp >= @since")
                    params.append({"name": "@since", "value": since})
                query = (
                    "SELECT TOP @limit * FROM c "
                    f"WHERE {' AND '.join(where)} "
                    "ORDER BY c.timestamp DESC"
                )
                activities = list(self.container.query_items(
                    query=query,
                    parameters=params,
                    partition_key=symbol,
                ))
                all_activities.extend(activities)

            # Sort merged results by timestamp (newest first) and store if non-empty
            if all_activities:
                all_activities.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
                result[symbol] = all_activities

        return result

    # ── Reports ──────────────────────────────────────────────────────

    def write_report(self, symbol: str, report_markdown: str,
                     cached_resources: list | None = None,
                     timestamp: str | None = None) -> dict:
        """Write a generated report document.

        Args:
            symbol: Ticker symbol (partition key).
            report_markdown: Full markdown report from the agent.
            cached_resources: List of data provider resources served from cache.
            timestamp: Override timestamp (ISO format). Defaults to now.

        Returns:
            The created CosmosDB document.
        """
        ts = timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_compact = ts.replace("-", "").replace(":", "").replace("T", "_")[:15]

        doc = {
            "id": f"{symbol}_report_{ts_compact}",
            "symbol": symbol,
            "doc_type": "report",
            "timestamp": ts,
            "report": report_markdown,
            "cached_resources": cached_resources or [],
        }
        return self.container.create_item(doc)

    def get_latest_report(self, symbol: str) -> dict | None:
        """Get the most recent report for a symbol.

        Returns:
            The report document, or None if no report exists.
        """
        query = (
            "SELECT TOP 1 * FROM c "
            "WHERE c.doc_type = 'report' "
            "ORDER BY c.timestamp DESC"
        )
        results = list(self.container.query_items(
            query=query,
            parameters=[],
            partition_key=symbol,
        ))
        return results[0] if results else None

    # ── Technical Analysis ────────────────────────────────────────────

    def write_technical_analysis(self, symbol: str, analysis_markdown: str,
                                 cached_resources: list | None = None,
                                 timestamp: str | None = None) -> dict:
        """Write a generated technical analysis document.

        Args:
            symbol: Ticker symbol (partition key).
            analysis_markdown: Full markdown analysis from the agent.
            cached_resources: List of data provider resources served from cache.
            timestamp: Override timestamp (ISO format). Defaults to now.

        Returns:
            The created CosmosDB document.
        """
        ts = timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_compact = ts.replace("-", "").replace(":", "").replace("T", "_")[:15]

        doc = {
            "id": f"{symbol}_technical_analysis_{ts_compact}",
            "symbol": symbol,
            "doc_type": "technical_analysis",
            "timestamp": ts,
            "analysis": analysis_markdown,
            "cached_resources": cached_resources or [],
        }
        return self.container.create_item(doc)

    def get_latest_technical_analysis(self, symbol: str) -> dict | None:
        """Get the most recent technical_analysis document for a symbol.

        Args:
            symbol: Ticker symbol (partition key).

        Returns:
            The latest technical_analysis document, or None if not found.
        """
        query = (
            "SELECT TOP 1 * FROM c "
            "WHERE c.symbol = @symbol "
            "AND c.doc_type = 'technical_analysis' "
            "ORDER BY c.timestamp DESC"
        )
        params = [{"name": "@symbol", "value": symbol}]
        results = list(self.container.query_items(
            query=query,
            parameters=params,
            partition_key=symbol,
        ))
        return results[0] if results else None

    # ── Telemetry ──────────────────────────────────────────────────────

    def write_telemetry(self, metric_type: str, data: dict) -> None:
        """Write a telemetry document (best-effort, never raises)."""
        if self.telemetry_container is None:
            return
        try:
            doc = {
                "id": str(uuid4()),
                "metric_type": metric_type,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "ttl": 2592000,  # 30 days
                **data,
            }
            self.telemetry_container.create_item(doc)
        except Exception as exc:
            logger.warning("Telemetry write failed (%s): %s", metric_type, exc)

    # ── Agent Execution Traces ─────────────────────────────────────────
    # Full request/response traces for observability. Stored in a dedicated
    # `agent_traces` container (partition /symbol) with a 90-day TTL for
    # automatic expiry, plus an explicit purge method for manual cleanup.

    AGENT_TRACE_TTL_SECONDS = 7776000  # 90 days

    def _ensure_agent_traces_container(self):
        """Return the agent_traces container, lazily (re)acquiring it if it was
        missing at startup (e.g. created after the app booted). Never raises."""
        if self.agent_traces_container is not None:
            return self.agent_traces_container
        try:
            container = self.database.get_container_client("agent_traces")
            container.read()
            self.agent_traces_container = container
            logger.info("Agent traces container acquired lazily.")
        except Exception:
            self.agent_traces_container = None
        return self.agent_traces_container

    def write_agent_trace(self, trace: dict) -> Optional[dict]:
        """Persist a single agent execution trace (best-effort, never raises).

        Expected keys (all optional except symbol/agent_type):
            symbol, agent_type, model, phase, system_prompt, user_message,
            response_text, skills (list), parsed (dict), is_alert (bool),
            duration_seconds (float), error (str), extra (dict), run_id (str),
            parent_trace_id (str).

        Honors a caller-supplied `id` (e.g. `AgentRunner._record_trace` minting
        its own `trace_id` up front so it can be threaded into a child trace's
        `parent_trace_id` before the write even happens); falls back to a
        freshly generated UUID when the caller doesn't supply one, exactly as
        before -- fully backward compatible with any existing/future caller
        that never passes `id`.
        """
        container = self._ensure_agent_traces_container()
        if container is None:
            return None
        try:
            doc = {
                "id": trace.get("id") or str(uuid4()),
                "doc_type": "agent_trace",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "ttl": self.AGENT_TRACE_TTL_SECONDS,
                "symbol": trace.get("symbol") or "_",
                **{k: v for k, v in trace.items() if k not in ("symbol", "id")},
            }
            return container.create_item(doc)
        except Exception as exc:
            logger.warning("Agent trace write failed: %s", exc)
            return None

    def list_agent_traces(self, limit: int = 100, symbol: str = None,
                          agent_type: str = None, alerts_only: bool = False,
                          before: str = None) -> list[dict]:
        """List recent agent traces (newest first), with optional filters.

        Returns lightweight rows (excludes the large prompt/response fields)
        suitable for a table view.
        """
        container = self._ensure_agent_traces_container()
        if container is None:
            return []
        try:
            filters = ["c.doc_type = 'agent_trace'"]
            params = []
            if symbol:
                filters.append("c.symbol = @symbol")
                params.append({"name": "@symbol", "value": symbol.upper()})
            if agent_type:
                filters.append("c.agent_type = @agent_type")
                params.append({"name": "@agent_type", "value": agent_type})
            if alerts_only:
                filters.append("c.is_alert = true")
            if before:
                filters.append("c.timestamp < @before")
                params.append({"name": "@before", "value": before})
            where = " AND ".join(filters)
            query = (
                "SELECT c.id, c.symbol, c.agent_type, c.model, c.phase, "
                "c.is_alert, c.duration_seconds, c.timestamp, c.error, "
                "c.activity_summary, c.confidence, c.activity, "
                "c.run_id, c.parent_trace_id "
                f"FROM c WHERE {where} ORDER BY c.timestamp DESC OFFSET 0 LIMIT @limit"
            )
            params.append({"name": "@limit", "value": int(limit)})
            return list(container.query_items(
                query=query, parameters=params, enable_cross_partition_query=True,
            ))
        except Exception as exc:
            logger.warning("Agent trace list failed: %s", exc)
            return []

    def get_agent_trace(self, trace_id: str) -> Optional[dict]:
        """Read a single full trace by id (cross-partition)."""
        container = self._ensure_agent_traces_container()
        if container is None:
            return None
        try:
            docs = list(container.query_items(
                query="SELECT * FROM c WHERE c.id = @id AND c.doc_type = 'agent_trace'",
                parameters=[{"name": "@id", "value": trace_id}],
                enable_cross_partition_query=True,
            ))
            return docs[0] if docs else None
        except Exception as exc:
            logger.warning("Agent trace read failed: %s", exc)
            return None

    def count_agent_traces(self) -> int:
        """Total number of stored agent traces."""
        container = self._ensure_agent_traces_container()
        if container is None:
            return 0
        try:
            docs = list(container.query_items(
                query="SELECT VALUE COUNT(1) FROM c WHERE c.doc_type = 'agent_trace'",
                enable_cross_partition_query=True,
            ))
            return int(docs[0]) if docs else 0
        except Exception as exc:
            logger.warning("Agent trace count failed: %s", exc)
            return 0

    def purge_agent_traces(self, older_than_days: Optional[int] = None) -> int:
        """Delete agent traces. If ``older_than_days`` is given, only delete
        traces older than that cutoff; otherwise delete all. Returns count.
        """
        container = self._ensure_agent_traces_container()
        if container is None:
            return 0
        try:
            if older_than_days is not None:
                cutoff = (datetime.now(timezone.utc)
                          - timedelta(days=older_than_days)).isoformat()
                query = ("SELECT c.id, c.symbol FROM c WHERE c.doc_type = 'agent_trace' "
                         "AND c.timestamp < @cutoff")
                params = [{"name": "@cutoff", "value": cutoff}]
            else:
                query = "SELECT c.id, c.symbol FROM c WHERE c.doc_type = 'agent_trace'"
                params = []
            docs = list(container.query_items(
                query=query, parameters=params, enable_cross_partition_query=True,
            ))
            deleted = 0
            for d in docs:
                try:
                    container.delete_item(
                        item=d["id"], partition_key=d.get("symbol") or "_",
                    )
                    deleted += 1
                except Exception as exc:
                    logger.warning("Failed to delete trace %s: %s", d.get("id"), exc)
            return deleted
        except Exception as exc:
            logger.warning("Agent trace purge failed: %s", exc)
            return 0

    def get_telemetry_stats(self) -> dict:
        """Aggregate telemetry stats bucketed by today / 7 days / 30 days.

        Returns:
            {
              "tv_fetch": {resource: {"today": {...}, "7d": {...}, "30d": {...}}},
              "agent_run": {agent_type: {"today": {...}, "7d": {...}, "30d": {...}}},
            }
        """
        if self.telemetry_container is None:
            return {}

        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoffs = {
            "today": today_start.isoformat(),
            "7d": (now - timedelta(days=7)).isoformat(),
            "30d": (now - timedelta(days=30)).isoformat(),
        }
        since = cutoffs["30d"]

        def _empty_tv_buckets() -> dict:
            return {k: {"total_duration": 0.0, "total_size": 0, "count": 0, "error_count": 0}
                    for k in cutoffs}

        def _empty_ar_buckets() -> dict:
            return {k: {"total_duration": 0.0, "count": 0} for k in cutoffs}

        try:
            # ── TV fetch stats ────────────────────────────────────────
            tv_query = (
                "SELECT * FROM c "
                "WHERE c.metric_type = 'tv_fetch' AND c.timestamp >= @since"
            )
            tv_docs = list(self.telemetry_container.query_items(
                query=tv_query,
                parameters=[{"name": "@since", "value": since}],
                enable_cross_partition_query=True,
            ))

            tv_agg: dict[str, dict] = {}
            for doc in tv_docs:
                res = doc.get("resource", "unknown")
                agg = tv_agg.setdefault(res, _empty_tv_buckets())
                ts = doc.get("timestamp", "")
                dur = doc.get("duration_seconds", 0)
                size = doc.get("response_size_chars", 0)
                error = doc.get("error", False)
                for period, cutoff in cutoffs.items():
                    if ts >= cutoff:
                        b = agg[period]
                        b["total_duration"] += dur
                        b["total_size"] += size
                        b["count"] += 1
                        if error:
                            b["error_count"] += 1

            tv_stats: dict[str, dict] = {}
            for res, periods in tv_agg.items():
                tv_stats[res] = {}
                for period, b in periods.items():
                    c = b["count"] or 1
                    tv_stats[res][period] = {
                        "avg_duration": round(b["total_duration"] / c, 1),
                        "avg_size": round(b["total_size"] / c),
                        "count": b["count"],
                        "error_count": b["error_count"],
                    }

            # ── Agent run stats ───────────────────────────────────────
            ar_query = (
                "SELECT * FROM c "
                "WHERE c.metric_type = 'agent_run' AND c.timestamp >= @since"
            )
            ar_docs = list(self.telemetry_container.query_items(
                query=ar_query,
                parameters=[{"name": "@since", "value": since}],
                enable_cross_partition_query=True,
            ))

            ar_agg: dict[str, dict] = {}
            for doc in ar_docs:
                at = doc.get("agent_type", "unknown")
                agg = ar_agg.setdefault(at, _empty_ar_buckets())
                ts = doc.get("timestamp", "")
                dur = doc.get("duration_seconds", 0)
                for period, cutoff in cutoffs.items():
                    if ts >= cutoff:
                        b = agg[period]
                        b["total_duration"] += dur
                        b["count"] += 1

            ar_stats: dict[str, dict] = {}
            for at, periods in ar_agg.items():
                ar_stats[at] = {}
                for period, b in periods.items():
                    c = b["count"] or 1
                    ar_stats[at][period] = {
                        "avg_duration": round(b["total_duration"] / c, 1),
                        "count": b["count"],
                    }

            return {"tv_fetch": tv_stats, "agent_run": ar_stats}

        except Exception as exc:
            logger.warning("Telemetry stats query failed: %s", exc)
            return {}

    def get_recent_fetch_errors(self, limit: int = 10) -> list:
        """Get most recent data fetch errors for display."""
        if self.telemetry_container is None:
            return []
        try:
            query = (
                "SELECT c.symbol, c.resource, c.timestamp, c.duration_seconds "
                "FROM c WHERE c.metric_type = 'tv_fetch' AND c.error = true "
                "ORDER BY c.timestamp DESC OFFSET 0 LIMIT @limit"
            )
            docs = list(self.telemetry_container.query_items(
                query=query,
                parameters=[{"name": "@limit", "value": limit}],
                enable_cross_partition_query=True,
            ))
            return docs
        except Exception:
            return []

    # ── Settings Management ────────────────────────────────────────────

    _SETTINGS_DOCUMENT_ID = "app-config"
    _COSMOS_SYSTEM_KEYS = {
        "_rid", "_self", "_etag", "_attachments", "_ts",
    }

    @classmethod
    def _settings_payload(cls, doc: dict) -> dict:
        return {
            key: copy.deepcopy(value)
            for key, value in doc.items()
            if key != "id" and key not in cls._COSMOS_SYSTEM_KEYS
        }

    def get_settings_required(self) -> dict:
        """Read settings/app-config, propagating connectivity failures."""
        if self.settings_container is None:
            raise RuntimeError("Settings container not available")
        try:
            doc = self.settings_container.read_item(
                item=self._SETTINGS_DOCUMENT_ID,
                partition_key=self._SETTINGS_DOCUMENT_ID,
            )
        except CosmosResourceNotFoundError:
            return {}
        return self._settings_payload(doc)

    def get_settings(self) -> dict:
        """Read the app settings document from CosmosDB.

        Returns empty dict if not found or if settings container is unavailable.
        """
        try:
            return self.get_settings_required()
        except Exception as exc:
            logger.warning("Failed to read settings from CosmosDB: %s", exc)
            return {}

    def update_settings(
        self,
        mutate: Callable[[dict], None],
        max_attempts: int = 4,
    ) -> dict:
        """Atomically mutate settings/app-config with optimistic concurrency."""
        if self.settings_container is None:
            raise RuntimeError("Settings container not available")

        for attempt in range(max_attempts):
            try:
                stored = self.settings_container.read_item(
                    item=self._SETTINGS_DOCUMENT_ID,
                    partition_key=self._SETTINGS_DOCUMENT_ID,
                )
                exists = True
            except CosmosResourceNotFoundError:
                stored = {"id": self._SETTINGS_DOCUMENT_ID}
                exists = False

            settings = self._settings_payload(stored)
            mutate(settings)
            body = {"id": self._SETTINGS_DOCUMENT_ID, **settings}

            try:
                if exists:
                    saved = self.settings_container.replace_item(
                        item=self._SETTINGS_DOCUMENT_ID,
                        body=body,
                        etag=stored.get("_etag"),
                        match_condition=MatchConditions.IfNotModified,
                    )
                else:
                    saved = self.settings_container.create_item(body=body)
                return self._settings_payload(saved)
            except CosmosHttpResponseError as exc:
                if exc.status_code not in (409, 412) or attempt + 1 >= max_attempts:
                    raise

        raise RuntimeError("Unable to update settings/app-config")

    def save_settings(self, settings: dict) -> dict:
        """Deep-merge settings into settings/app-config without dropping fields."""
        def merge(current: dict) -> None:
            def deep_merge(target: dict, updates: dict) -> None:
                for key, value in updates.items():
                    if isinstance(value, dict) and isinstance(target.get(key), dict):
                        deep_merge(target[key], value)
                    else:
                        target[key] = copy.deepcopy(value)

            deep_merge(current, settings)

        return self.update_settings(merge)

    def merge_defaults(self, defaults: dict) -> dict:
        """Deep-merge: read current settings from CosmosDB.

        For any key in `defaults` that doesn't exist in the stored doc, add it.
        Never overwrite existing keys. This is called at startup with the
        config.yaml contents (excluding credentials) as defaults.

        Args:
            defaults: Default settings from config.yaml (excluding azure/cosmosdb)

        Returns:
            The merged settings document
        """
        if self.settings_container is None:
            logger.warning("Settings container unavailable — skipping merge_defaults")
            return {}

        stored = self.get_settings()

        def deep_merge(base: dict, new_vals: dict) -> dict:
            """Recursively merge new_vals into base.

            Rules:
            - If key exists in new_vals but not in base → add it
            - If key exists in both and both are dicts → recurse
            - If key exists in both and base value is NOT a dict → keep base (never overwrite)
            - If key exists in base but not in new_vals → keep it
            """
            result = base.copy()
            for key, val in new_vals.items():
                if key not in result:
                    # Key doesn't exist in stored → add it
                    result[key] = val
                elif isinstance(result[key], dict) and isinstance(val, dict):
                    # Both are dicts → recurse
                    result[key] = deep_merge(result[key], val)
                # else: key exists in stored and is not a dict → keep stored value
            return result

        merged = deep_merge(stored, defaults)

        # Save the merged result back to CosmosDB
        try:
            self.save_settings(merged)
            logger.info("Settings merged and saved to CosmosDB")
        except Exception as exc:
            logger.warning("Failed to save merged settings to CosmosDB: %s", exc)

        return merged

    # ── Data Provider Health Status ───────────────────────────────────

    def get_tv_health(self) -> dict:
        """Read the data provider health status document.

        Returns dict with keys: is_healthy, last_check, last_error, last_error_time.
        Returns a default "healthy" dict if no status doc exists.
        """
        if self.settings_container is None:
            return {"is_healthy": True, "last_check": None}
        try:
            doc = self.settings_container.read_item(
                item="tv-health", partition_key="tv-health",
            )
            return {k: v for k, v in doc.items()
                    if k not in ("id", "_rid", "_self", "_etag", "_attachments", "_ts")}
        except CosmosResourceNotFoundError:
            return {"is_healthy": True, "last_check": None}
        except Exception as exc:
            logger.warning("Failed to read TV health status: %s", exc)
            return {"is_healthy": True, "last_check": None}

    def update_tv_health(self, *, is_healthy: bool,
                         error: str | None = None) -> None:
        """Upsert the data provider health status document (best-effort)."""
        if self.settings_container is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        try:
            current = self.get_tv_health()
            doc = {
                "id": "tv-health",
                "is_healthy": is_healthy,
                "last_check": now,
            }
            if is_healthy:
                doc["last_success"] = now
                doc["last_error"] = current.get("last_error")
                doc["last_error_time"] = current.get("last_error_time")
            else:
                doc["last_error"] = error or "403 Forbidden"
                doc["last_error_time"] = now
                doc["last_success"] = current.get("last_success")
            self.settings_container.upsert_item(doc)
        except Exception as exc:
            logger.warning("Failed to update TV health status: %s", exc)

    # ── DGI Screener ──────────────────────────────────────────────────

    def get_dgi_top(self) -> list[dict]:
        """Get current DGI top entries from the dgi_screener container."""
        if self.dgi_screener_container is None:
            return []
        try:
            query = (
                "SELECT * FROM c WHERE c.doc_type = 'dgi_top' "
                "ORDER BY c.rank ASC"
            )
            return list(self.dgi_screener_container.query_items(
                query=query,
                enable_cross_partition_query=True,
            ))
        except Exception as exc:
            logger.warning("Failed to read DGI top entries: %s", exc)
            return []

    def upsert_dgi_top(self, entries: list) -> None:
        """Upsert each DGI top entry (id: top_{symbol})."""
        if self.dgi_screener_container is None:
            logger.warning("DGI Screener container unavailable — skipping upsert")
            return
        for entry in entries:
            try:
                self.dgi_screener_container.upsert_item(entry)
            except Exception as exc:
                logger.warning(
                    "Failed to upsert DGI entry %s: %s",
                    entry.get("symbol", "?"), exc,
                )

    def delete_dgi_dropped(self, symbols: list) -> None:
        """Delete entries no longer in the top 20."""
        if self.dgi_screener_container is None:
            return
        for symbol in symbols:
            try:
                self.dgi_screener_container.delete_item(
                    item=f"top_{symbol}",
                    partition_key=symbol,
                )
            except CosmosResourceNotFoundError:
                pass
            except Exception as exc:
                logger.warning("Failed to delete DGI entry %s: %s", symbol, exc)

    def write_dgi_snapshot(self, snapshot: dict) -> None:
        """Write a daily snapshot document to the dgi_screener container."""
        if self.dgi_screener_container is None:
            logger.warning("DGI Screener container unavailable — skipping snapshot")
            return
        try:
            self.dgi_screener_container.upsert_item(snapshot)
        except Exception as exc:
            logger.warning("Failed to write DGI snapshot: %s", exc)

    def is_symbol_watched(self, symbol: str) -> bool:
        """Check if a symbol exists in the symbols container."""
        try:
            doc = self.get_symbol(symbol)
            return doc is not None
        except Exception:
            return False

    # ── Calendar Events ───────────────────────────────────────────────

    def upsert_calendar_event(self, symbol: str, event_type: str,
                              date: str, has_active_position: bool = False):
        """Upsert a calendar event (earnings or ex_dividend) for a symbol."""
        if not self.calendar_container:
            self._init_calendar_container()
        if not self.calendar_container:
            return None
        doc = {
            "id": f"{symbol}_{event_type}",
            "symbol": symbol,
            "type": event_type,
            "date": date,
            "has_active_position": has_active_position,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            return self.calendar_container.upsert_item(doc)
        except Exception as exc:
            logger.warning("Failed to upsert calendar event for %s: %s", symbol, exc)
            return None

    def get_calendar_events(self, symbol: str | None = None) -> list:
        """Return saved events, including past dates, optionally for one symbol."""
        if not self.calendar_container:
            self._init_calendar_container()
        if not self.calendar_container:
            return []
        try:
            query = "SELECT c.symbol, c.type, c.date, c.has_active_position, c.updated_at FROM c"
            scope = {"enable_cross_partition_query": True}
            if symbol is not None:
                query += " WHERE c.symbol = @symbol"
                scope = {
                    "parameters": [{"name": "@symbol", "value": symbol}],
                    "partition_key": symbol,
                }
            return list(self.calendar_container.query_items(query=query, **scope))
        except Exception as exc:
            logger.warning("Failed to read calendar events: %s", exc)
            return []

    def get_next_earnings_date(self, symbol: str) -> str | None:
        """Return the next stored earnings date for a symbol, or None."""
        if not self.calendar_container:
            self._init_calendar_container()
        if not self.calendar_container:
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        query = (
            "SELECT c.date FROM c "
            "WHERE c.type = @type AND c.symbol = @symbol AND c.date >= @today "
            "ORDER BY c.date ASC"
        )
        try:
            items = list(self.calendar_container.query_items(
                query=query,
                parameters=[
                    {"name": "@type", "value": "earnings"},
                    {"name": "@symbol", "value": symbol},
                    {"name": "@today", "value": today},
                ],
                partition_key=symbol,
            ))
            return items[0].get("date") if items else None
        except Exception as exc:
            logger.warning("Failed to read next earnings date for %s: %s", symbol, exc)
            return None

    def get_next_calendar_event_date(self, symbol: str, event_type: str) -> str | None:
        """Return the next stored calendar-event date of ``event_type``, or None.

        Generic sibling of :meth:`get_next_earnings_date`. ``event_type`` is e.g.
        ``"earnings"`` or ``"ex_dividend"``.
        """
        if not self.calendar_container:
            self._init_calendar_container()
        if not self.calendar_container:
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        query = (
            "SELECT c.date FROM c "
            "WHERE c.type = @type AND c.symbol = @symbol AND c.date >= @today "
            "ORDER BY c.date ASC"
        )
        try:
            items = list(self.calendar_container.query_items(
                query=query,
                parameters=[
                    {"name": "@type", "value": event_type},
                    {"name": "@symbol", "value": symbol},
                    {"name": "@today", "value": today},
                ],
                partition_key=symbol,
            ))
            return items[0].get("date") if items else None
        except Exception as exc:
            logger.warning(
                "Failed to read next %s date for %s: %s", event_type, symbol, exc
            )
            return None

    def delete_calendar_events_for_symbol(self, symbol: str):
        """Delete all calendar events for a symbol."""
        if not self.calendar_container:
            return
        try:
            items = list(self.calendar_container.query_items(
                query="SELECT c.id FROM c WHERE c.symbol = @symbol",
                parameters=[{"name": "@symbol", "value": symbol}],
                partition_key=symbol,
            ))
            for item in items:
                self.calendar_container.delete_item(
                    item=item["id"], partition_key=symbol
                )
        except Exception as exc:
            logger.warning("Failed to delete calendar events for %s: %s", symbol, exc)
