"""Pure, informational intraday comparison against one monitor activity.

Gap uses the dashboard convention (underlying minus strike, divided by
strike). A 0.25/0.75/1.5 percentage-point gap move, 0.025/0.075/0.15
absolute-delta move, or 2/5/10 percentage-point P&L move earns level 1/2/3.
Opposing meaningful component directions are mixed, not averaged away.
This is not a trade recommendation.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any

DEFAULT_CRON = "*/10 15-21 * * 1-5"
MAX_AGE_SECONDS = 1200


def current_moneyness(price: float, strike: float, option_type: str) -> str:
    """Follow monitor assessments: ATM within one percent of strike."""
    gap = (price - strike) / strike
    if abs(gap) <= 0.01:
        return "ATM"
    in_the_money = gap > 0 if option_type == "call" else gap < 0
    return "ITM" if in_the_money else "OTM"


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.astimezone(timezone.utc) if result.tzinfo else None


def compare_pulse(
    *,
    identity: dict,
    baseline: dict,
    evidence: dict,
    now: datetime,
    max_age_seconds: int = 1200,
) -> dict:
    """Compare independently timestamped metrics; unknown inputs fail closed.

    ``baseline`` must carry an activity id and the exact position identity.
    Evidence entries are ``{value, as_of}``; as_of is a provider-observation
    timestamp, not the time the job fetched or derived the value.
    """
    unavailable = {"state": "unavailable", "level": 0, "components": {}}
    if now.tzinfo is None or max_age_seconds <= 0:
        return unavailable
    now = now.astimezone(timezone.utc)
    fields = ("position_id", "symbol", "option_type", "strike", "expiration")
    if not baseline.get("activity_id") or not baseline.get("timestamp"):
        return unavailable
    if any(identity.get(key) in (None, "") for key in fields):
        return unavailable
    if any(baseline.get(key) != identity.get(key) for key in fields):
        return unavailable
    option_type = identity["option_type"]
    strike = _number(identity["strike"])
    baseline_time = _time(baseline["timestamp"])
    if option_type not in ("call", "put") or strike is None or strike <= 0:
        return unavailable
    if baseline_time is None or baseline_time > now:
        return unavailable

    components = {}
    directions = []
    levels = []
    specs = (
        ("price", "underlying_price", (0.25, 0.75, 1.5)),
        ("delta", "delta", (0.025, 0.075, 0.15)),
        ("pnl_pct", "pnl_pct", (2.0, 5.0, 10.0)),
    )
    for metric, baseline_key, thresholds in specs:
        observation = evidence.get(metric)
        if not isinstance(observation, dict):
            continue
        current = _number(observation.get("value"))
        prior = _number(baseline.get(baseline_key))
        observed_at = _time(observation.get("as_of"))
        if current is None or prior is None or observed_at is None:
            continue
        age = (now - observed_at).total_seconds()
        if age < 0 or age > max_age_seconds or observed_at < baseline_time:
            continue
        if metric == "price":
            if current <= 0 or prior <= 0:
                continue
            change = (current - prior) / strike * 100
            benefit = -change if option_type == "call" else change
        elif metric == "delta":
            if abs(current) > 1 or abs(prior) > 1:
                continue
            change = abs(current) - abs(prior)
            benefit = -change
        else:
            change = current - prior
            benefit = change
        level = sum(abs(benefit) >= threshold for threshold in thresholds)
        direction = 0 if not level else (1 if benefit > 0 else -1)
        components[metric] = {
            "baseline": prior,
            "now": current,
            "change": change,
            "as_of": observation["as_of"],
            "direction": direction,
            "level": level,
        }
        if metric == "pnl_pct":
            components[metric]["mark"] = observation.get("mark")
            components[metric]["ask"] = observation.get("ask")
        if direction:
            directions.append(direction)
            levels.append(level)

    if not components:
        return {
            **unavailable,
            "activity_id": baseline["activity_id"],
            "baseline_at": baseline["timestamp"],
        }
    state = (
        "mixed" if 1 in directions and -1 in directions
        else "improving" if 1 in directions
        else "deteriorating" if -1 in directions
        else "unchanged"
    )
    return {
        "state": state,
        "level": max(levels, default=0),
        "activity_id": baseline["activity_id"],
        "baseline_at": baseline["timestamp"],
        "components": components,
    }


def pulse_status_signature(documents: dict, enabled: dict, now: datetime) -> str | None:
    """Bounded revision/freshness signature; no dashboard reconstruction."""
    entries = []
    for symbol, document in sorted(documents.items()):
        if not isinstance(document, dict):
            continue
        records = document.get("records")
        if not isinstance(records, dict):
            continue
        for position_id, record in sorted(records.items()):
            if not isinstance(record, dict):
                continue
            identity = record.get("identity")
            baseline = record.get("baseline")
            evidence = record.get("evidence")
            if not all(isinstance(item, dict) for item in (identity, baseline, evidence)):
                continue
            option_type = identity.get("option_type")
            if option_type not in ("call", "put") or not enabled.get(f"open_{option_type}_monitor", True):
                continue
            pulse = compare_pulse(identity=identity, baseline=baseline, evidence=evidence, now=now)
            revision = document.get("_etag") or json.dumps(record, sort_keys=True, default=str)
            entries.append([symbol, position_id, revision, pulse["state"], sorted(pulse["components"])])
    if not entries:
        return None
    encoded = json.dumps(entries, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()
