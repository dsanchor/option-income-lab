"""Refresh latest-only monitor pulse inputs; never write activities or snapshots."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timezone

from src.config import is_monitor_agent_enabled
from src.intraday_pulse import _number, _time
from src.options_chain_view import usable_greek, usable_quote
from src.portfolio.provider_symbols import resolve_yfinance_symbol
from src.symbol_pricing import _fetch_yf_info

logger = logging.getLogger(__name__)

_PROVIDER_TIMEOUT_SECONDS = 20.0
_JOB_TIMEOUT_SECONDS = 240.0
_MAX_PENDING_FETCHES = 8
_fetch_lock = threading.Lock()
_fetches: dict[str, Future] = {}


class PulseRunError(RuntimeError):
    """A completed pulse sweep with one or more failed positions."""

    def __init__(self, summary):
        self.summary = summary
        super().__init__(
            f"Intraday Pulse: {summary['failed']} positions failed, "
            f"{summary['cleanup_failed']} cleanup failures, "
            f"{summary['positions']} positions processed"
        )
        self.public_message = str(self)


def _start_fetch(symbol):
    """Reuse a hung request rather than creating another thread each sweep."""
    with _fetch_lock:
        existing = _fetches.get(symbol)
        if existing is not None:
            return existing
        if len(_fetches) >= _MAX_PENDING_FETCHES:
            raise RuntimeError("Too many outstanding pulse quote requests")
        future = Future()
        _fetches[symbol] = future

    def fetch():
        try:
            future.set_result(_fetch_yf_info(symbol))
        except Exception as exc:  # noqa: BLE001
            future.set_exception(exc)
        finally:
            with _fetch_lock:
                if _fetches.get(symbol) is future:
                    del _fetches[symbol]

    try:
        threading.Thread(target=fetch, daemon=True, name=f"PulseQuote-{symbol}").start()
    except Exception:
        with _fetch_lock:
            if _fetches.get(symbol) is future:
                del _fetches[symbol]
        raise
    return future


async def _fetch_price_info(symbol, timeout):
    wrapped = asyncio.wrap_future(_start_fetch(symbol))
    try:
        return await asyncio.wait_for(asyncio.shield(wrapped), timeout=timeout)
    except TimeoutError:
        # A timed-out provider may complete after this event loop is closed.
        wrapped.add_done_callback(lambda future: None if future.cancelled() else future.exception())
        raise


def _identity(symbol, position):
    from src.position_expiration import validate_position_expiration

    strike = _number(position.get("strike"))
    kind = position.get("type")
    position_id = position.get("position_id")
    expiration = position.get("expiration")
    if (not symbol or not isinstance(position_id, str) or not position_id.strip()
            or kind not in ("call", "put") or not strike or strike <= 0):
        return None
    try:
        expiration = validate_position_expiration(expiration)
    except ValueError:
        return None
    return {
        "symbol": symbol, "position_id": position_id, "option_type": kind,
        "strike": strike, "expiration": expiration,
    }


def _baseline(cosmos, identity, position):
    from src.position_expiration import monitoring_after_expiration_correction

    agent = "open_call_monitor" if identity["option_type"] == "call" else "open_put_monitor"
    activities = cosmos.get_recent_activities(
        identity["symbol"], agent, max_entries=200,
        position_id=identity["position_id"], include_alerts=True,
    )
    activity = next((a for a in activities if str(a.get("activity", "")).upper() != "SKIPPED"), None)
    if not activity:
        return None
    # Never substitute an older activity when a new one has an ambiguous or
    # mismatched identity.
    if (
        activity.get("position_id") != identity["position_id"]
        or activity.get("symbol") != identity["symbol"]
        or activity.get("option_type") != identity["option_type"]
        or _number(activity.get("strike")) != identity["strike"]
        or activity.get("expiration") != identity["expiration"]
        or not activity.get("id")
        or _time(activity.get("timestamp")) is None
        or not monitoring_after_expiration_correction(position, activity)
    ):
        return None
    snapshot = next((
        s for s in cosmos.get_position_snapshots(identity["symbol"], identity["position_id"], limit=200)
        if s.get("timestamp") == activity["timestamp"]
        and _number(s.get("strike")) == identity["strike"]
        and s.get("expiration") == identity["expiration"]
        and s.get("dps_score") is None
    ), {})
    underlying_price = _number(activity.get("underlying_price"))
    if underlying_price is None:
        underlying_price = _number(snapshot.get("underlying_price"))
    return {
        **identity,
        "activity_id": activity["id"],
        "timestamp": activity["timestamp"],
        "underlying_price": underlying_price,
        "delta": _number(activity.get("delta")),
        "pnl_pct": _number(snapshot.get("pnl_pct")),
        "premium_received": _number(snapshot.get("premium_received")),
    }


def _price(info, fetched_at):
    if not isinstance(info, dict):
        return None
    price = _number(info.get("regularMarketPrice"))
    timestamp = _number(info.get("regularMarketTime"))
    if price is None or price <= 0 or timestamp is None:
        return None
    try:
        observed_at = datetime.fromtimestamp(timestamp, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    if observed_at > fetched_at:
        return None
    return {"value": price, "as_of": observed_at.isoformat()}


def _option_evidence(chain, identity, baseline, now):
    """Consume only individually provider-timestamped fields, never cache time."""
    if not isinstance(chain, dict):
        return {}
    side = "calls" if identity["option_type"] == "call" else "puts"
    sides = chain.get(side)
    if not isinstance(sides, dict):
        return {}
    bucket = sides.get(identity["expiration"].replace("-", ""), {})
    if not isinstance(bucket, dict):
        return {}
    contract = next((v for k, v in bucket.items() if _number(k) == identity["strike"]), None)
    if not isinstance(contract, dict):
        return {}
    meta = contract.get("_meta")
    if not isinstance(meta, dict):
        return {}
    timestamps = meta.get("field_asof")
    if not isinstance(timestamps, dict) or meta.get("carried"):
        return {}
    result = {}
    # Delta is usable only if the provider explicitly timestamps it; a
    # recomputation timestamp does not establish freshness of its inputs.
    delta = usable_greek(contract, "delta")
    if (meta.get("delta_source") == "provider" and meta.get("greeks_valid") is not False and delta is not None
            and _time(timestamps.get("delta"))):
        result["delta"] = {"value": delta, "as_of": timestamps["delta"]}
    bid, ask = usable_quote(contract, "bid"), usable_quote(contract, "ask")
    bid_time, ask_time = _time(timestamps.get("bid")), _time(timestamps.get("ask"))
    premium = _number(baseline.get("premium_received"))
    if (bid and ask and bid > 0 and ask > 0 and bid <= ask
            and bid_time and ask_time and bid_time <= now and ask_time <= now
            and premium and premium > 0):
        from src.options_math import robust_mid_optional

        mark = robust_mid_optional(bid, ask)
        result["pnl_pct"] = {
            "value": (premium - mark) / premium * 100,
            "as_of": min(bid_time, ask_time).isoformat(),
            "mark": mark, "ask": ask,
        }
    return result


async def run_intraday_pulse(cosmos, cache, *, now=None, config=None):
    if cosmos is None:
        raise RuntimeError("Pulse requires Cosmos")
    test_now = now
    now = now or datetime.now(timezone.utc)
    deadline = time.monotonic() + _JOB_TIMEOUT_SECONDS
    symbols = cosmos.list_symbols()
    active = {}
    for doc in symbols:
        symbol = doc.get("symbol")
        positions = [
            p for p in doc.get("positions", [])
            if p.get("status") == "active"
            and p.get("type") in ("call", "put")
            and is_monitor_agent_enabled(config, f"open_{p['type']}_monitor")
        ]
        identities = [(_identity(symbol, p), p) for p in positions]
        identities = [(identity, p) for identity, p in identities if identity]
        if identities:
            active[symbol] = (doc, identities)
    existing = cosmos.get_intraday_pulse_documents()
    failures = set()
    cleanup_failed = 0
    count = 0
    for symbol in set(existing) - set(active):
        try:
            cosmos.delete_intraday_pulse_document(symbol)
        except Exception:
            logger.exception("Pulse cleanup failed for %s", symbol)
            cleanup_failed += 1
    for symbol, (doc, positions) in active.items():
        processed = 0
        old_records = existing.get(symbol, {}).get("records", {})
        if not isinstance(old_records, dict):
            old_records = {}
        records = {
            identity["position_id"]: old_records[identity["position_id"]]
            for identity, _ in positions
            if isinstance(old_records.get(identity["position_id"]), dict)
            and old_records[identity["position_id"]].get("identity") == identity
        }
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Pulse sweep deadline exceeded")
            exchange = (doc.get("exchange") or "").strip().upper()
            security_id = doc.get("security_id") or (f"{exchange}:{symbol}" if exchange else "")
            security = None
            if security_id and getattr(cosmos, "container", None) is not None:
                from src.portfolio.cosmos_securities import CosmosSecuritiesService

                security = CosmosSecuritiesService(cosmos.container).get_security(security_id)
            provider_symbol = resolve_yfinance_symbol(symbol, exchange, security)
            if not provider_symbol:
                raise RuntimeError("No Yahoo symbol mapping")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Pulse sweep deadline exceeded")
            info = await _fetch_price_info(
                provider_symbol, min(_PROVIDER_TIMEOUT_SECONDS, remaining),
            )
            if not isinstance(info, dict) or not info:
                raise RuntimeError("Yahoo price provider returned no data")
            if info and info.get("symbol") and info["symbol"].upper() != provider_symbol.upper():
                raise RuntimeError("Yahoo returned a different symbol")
            fetched_at = test_now or datetime.now(timezone.utc)
            price = _price(info, fetched_at)
            if price is None:
                raise RuntimeError("Yahoo price or provider timestamp is unavailable or invalid")
            raw = cache.get(symbol)
            try:
                chain = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                chain = {}
            for identity, position in positions:
                try:
                    baseline = _baseline(cosmos, identity, position)
                    if not baseline:
                        records.pop(identity["position_id"], None)
                        continue
                    evidence = _option_evidence(chain, identity, baseline, fetched_at)
                    if price:
                        evidence["price"] = price
                    records[identity["position_id"]] = {
                        "identity": identity, "baseline": baseline, "evidence": evidence,
                    }
                    processed += 1
                except Exception:
                    failures.add((symbol, identity["position_id"]))
                    logger.exception("Pulse baseline failed for %s/%s", symbol, identity["position_id"])
        except Exception:
            logger.exception("Pulse refresh failed for %s", symbol)
            failures.update((symbol, identity["position_id"]) for identity, _ in positions)
        try:
            if records != old_records:
                cosmos.put_intraday_pulse_document(symbol, records)
            count += processed
        except Exception:
            failures.update((symbol, identity["position_id"]) for identity, _ in positions)
            logger.exception("Pulse persistence failed for %s", symbol)
    summary = {"positions": count, "failed": len(failures), "cleanup_failed": cleanup_failed}
    if failures or cleanup_failed:
        raise PulseRunError(summary)
    return summary
