import asyncio
from copy import deepcopy
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
import json
import logging
import math
import os
import re
import time
import traceback
import warnings
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", message=r".*experimental.*")

from agent_framework import Agent, MCPStreamableHTTPTool, SkillsProvider

from .cosmos_db import CosmosDBService, is_watchlist_paused
from .llm import LlmConfig, create_async_chat_client, temperature_options
from .chat_mcp_instructions import CHAT_MCP_INSTRUCTIONS, OIL_CHAT_TOOLS
from .context import ContextProvider
from .options_chain_filters import (
    filter_options_chain_by_type,
    filter_options_chain_for_position,
    filter_options_chain_by_delta,
    filter_options_chain_by_roll_direction,
    format_roll_candidates_table,
    exclude_contract,
    get_contract,
)
from .options_math import executable_buyback_ask, robust_mid_optional
from .volatility import format_volatility_block
from .yfinance_data_provider import YFinanceDataProvider, create_provider, get_shared_provider, OPTIONS_CHAIN_SCHEMA_DESCRIPTION
from .supervisor_instructions import get_supervisor_instructions, SUPERVISOR_OUTPUT_SCHEMA, DUAL_ROLL_AUDIT
from .alpha_instructions import get_alpha_instructions, ALPHA_OUTPUT_SCHEMA, RELAXABLE_PARAMETERS, DUAL_ROLL_COMPARISON
from .rule_evaluator import (
    add_ex_dividend_diagnostic,
    build_buy_tracker_evidence,
    build_rule_evaluation,
    merge_phase_evaluations,
    normalize_buy_tracker_activity,
)
from .category_params import normalize_category
from .ex_dividend_diagnostic import build_ex_dividend_evidence
from .dual_roll import build_roll_alternatives, build_roll_pair_context, roll_source_available, scope_alpha_review, scope_supervisor_review
from .sell_technical_instructions import MONITOR_TECHNICAL_EVIDENCE_INSTRUCTIONS

# Canonical timestamp format — used for ALL activity and alert log entries.
# ISO 8601 with UTC indicator to avoid timezone ambiguity.
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Valid action values for Phase 1 → Phase 2 handoff and Phase 2 output.
# Bare "ROLL" is NEVER valid — a direction is always required.
VALID_ROLL_ACTIONS = {
    "ROLL_DOWN", "ROLL_UP", "ROLL_OUT",
    "ROLL_UP_AND_OUT", "ROLL_DOWN_AND_OUT",
}
VALID_PHASE2_ACTIVITIES = VALID_ROLL_ACTIONS | {"WAIT", "CLOSE"}

_PROFIT_ONLY_RISK_FLAGS = frozenset({
    "profit_optimization",
    "profit_optimization_no_roll",
    "profit_target_reached",
    "close_for_profit",
    "incomplete_data",
})
_QUOTE_DEPENDENT_RISK_FLAGS = frozenset({
    "profit_optimization",
    "profit_optimization_no_roll",
    "profit_target_reached",
    "close_for_profit",
    "no_viable_roll",
})
_FORCED_ROLL_EARNINGS_RESULTS = frozenset({
    "ROLL_RECOMMENDED",
    "ROLL_URGENTLY",
    "CLOSE_OR_ROLL",
})

# ---------------------------------------------------------------------------
# Debug logging setup – console only
# ---------------------------------------------------------------------------
os.makedirs("logs", exist_ok=True)

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

_fmt = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

_console_handler = logging.StreamHandler()
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(_fmt)

logger.addHandler(_console_handler)


def _monitor_technical_evidence(data: dict) -> tuple[dict | None, str]:
    """Return a JSON-safe source snapshot and its assessment prompt section."""
    try:
        raw = data.get("sell_technical_evidence")
        evidence = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(evidence, dict):
            raise TypeError("Technical evidence is not an object")
        serialized = json.dumps(evidence, allow_nan=False)
    except (TypeError, ValueError):
        return None, "\n--- TECHNICAL EVIDENCE ---\nUnavailable; do not infer missing values.\n"
    return json.loads(serialized), f"\n--- TECHNICAL EVIDENCE (daily bars) ---\n{serialized}\n"


class _FinancialNewsMCPTool(MCPStreamableHTTPTool):
    async def _ensure_connected(self) -> None:
        # Pinned FinanceNews-MCP rejects ping with HTTP 400, which aborts the
        # SDK transport. Keep SDK discovery/calls, but skip its optional ping.
        if not self.is_connected or self.session is None:
            await self.connect()


@asynccontextmanager
async def _api_chat_news_tool(url: str | None):
    if not url:
        yield None
        return
    tool = _FinancialNewsMCPTool(
        name="financial-news-mcp",
        url=url,
        request_timeout=10,
        load_prompts=False,
        allowed_tools=["get_financial_news"],
        terminate_on_close=False,
    )
    available = False
    try:
        try:
            async with asyncio.timeout(15):
                await tool.connect()
                if not any(f.name == "get_financial_news" for f in tool.functions):
                    raise RuntimeError("News MCP did not expose get_financial_news")
            available = True
        except Exception:
            logger.warning(
                "Optional financial news MCP discovery failed; continuing Chat without news",
                exc_info=True,
            )
        yield tool if available else None
    finally:
        try:
            await tool.close()
        except Exception:
            logger.warning("Optional financial news MCP cleanup failed", exc_info=True)


class ChatMCPConnectionError(RuntimeError):
    """A configured chat capability could not complete its turn."""


@asynccontextmanager
async def chat_mcp_tools(
    instructions: str, *, mcp_url: str | None = None,
    financial_news_mcp_url: str | None = None,
):
    """Own one turn's shared MCP sessions; absent business configuration is explicit."""
    instructions += "\n\n" + CHAT_MCP_INSTRUCTIONS
    async with AsyncExitStack() as stack:
        tools = []
        if mcp_url:
            tool = MCPStreamableHTTPTool(
                name="oil-mcp", url=mcp_url, request_timeout=30,
                allowed_tools=OIL_CHAT_TOOLS, load_prompts=False,
            )
            try:
                await stack.enter_async_context(tool)
            except Exception as exc:
                try:
                    await tool.close()
                except Exception:
                    logger.warning("Business MCP cleanup failed after connection failure", exc_info=True)
                raise ChatMCPConnectionError("Chat business MCP server is unavailable") from exc
            if not tool.functions:
                raise ChatMCPConnectionError("No allowed business MCP tools are available")
            tools.append(tool)
        else:
            instructions += (
                "\nBusiness MCP tools are unavailable for this turn. For business facts, "
                "use only supplied context; explicitly disclose this limitation when current business "
                "data is needed. Never pretend you retrieved live data."
            )
        news_tool = await stack.enter_async_context(
            _api_chat_news_tool(financial_news_mcp_url)
        )
        if news_tool is not None:
            tools.append(news_tool)
        else:
            instructions += (
                "\nFinancial news access is unavailable for this turn. "
                "If current news is needed, explicitly say you cannot retrieve it; "
                "do not invent headlines or treat this as evidence that no news/events exist."
            )
        yield tools, instructions


async def run_contextual_chat(
    *, client, name: str, instructions: str, message: str, options=None,
):
    """Execute a contextual turn using only server-configured shared MCPs."""
    try:
        async with chat_mcp_tools(
            instructions,
            mcp_url=os.environ.get("OIL_MCP_URL", "").strip() or None,
            financial_news_mcp_url=os.environ.get("FINANCIAL_NEWS_MCP_URL", "").strip() or None,
        ) as (tools, system_instructions):
            agent = Agent(
                client=client, name=name, instructions=system_instructions, tools=tools,
            )
            result = await agent.run(message, **({"options": options} if options is not None else {}))
            return (result.text or str(result)).strip()
    except ChatMCPConnectionError:
        raise
    except Exception as exc:
        raise ChatMCPConnectionError("Chat tools or configured model are unavailable") from exc


class AgentRunner:
    """Manages agent execution using Microsoft Agent Framework with yfinance pre-fetch."""

    PROLONGED_WAIT_THRESHOLD = 5
    SUPERVISOR_COOLDOWN = 3  # WAITs between repeated supervisor/alpha reviews

    @staticmethod
    def _normalize_llm_config(value: LlmConfig | dict) -> LlmConfig:
        """Convert raw dict or LlmConfig to a guaranteed LlmConfig instance,
        preserving all fields (provider, api_key, endpoint, etc.)."""
        if isinstance(value, LlmConfig):
            return value
        if isinstance(value, dict):
            # Handle partial dicts that omit optional fields
            normalized = {
                "provider": value.get("provider", "azure"),
                "api_key": value.get("api_key", ""),
                "endpoint": value.get("endpoint"),
            }
            return LlmConfig(**normalized)
        raise TypeError(f"Expected LlmConfig or dict, got {type(value).__name__}")

    def __init__(self, llm: LlmConfig, model: str, telegram_notifier=None,
                 project_endpoint: str = None, api_key: str = None,
                 plan_monitor_model: str = None,
                 function_llms: Dict[str, LlmConfig] | None = None,
                 function_models: Dict[str, str] | None = None):
        """Initialize the agent runner.

        Args:
            llm: Provider credentials (azure or gemini)
            model: Default model name / deployment
            telegram_notifier: Optional TelegramNotifier for alert notifications
            project_endpoint: Deprecated — use llm= (Azure backward compat)
            api_key: Deprecated — use llm=
            function_llms: Per-function provider configurations
            function_models: Per-function model deployments
        """
        if project_endpoint is not None and api_key is not None:
            llm = LlmConfig(provider='azure', api_key=api_key, endpoint=project_endpoint)
        self._llm = self._normalize_llm_config(llm)
        self._active_llm: ContextVar[LlmConfig | None] = ContextVar(
            "agent_runner_llm", default=None
        )
        self._function_llms = {
            k: self._normalize_llm_config(v) for k, v in (function_llms or {}).items()
        }
        self._function_models: Dict[str, str] = dict(function_models or {})
        self._default_model = model
        self._plan_monitor_model = plan_monitor_model or "gpt-5.4-mini"
        self._clients: Dict[tuple[str, str, str], object] = {}
        self.telegram_notifier = telegram_notifier

        # Native skills providers
        self._skills_providers: Dict[str, SkillsProvider] = {}
        self._skills_dir = Path(__file__).parent / "skills"

    def _resolve_model_deployment(
        self,
        model: str | None = None,
        function_id: str | None = None,
    ) -> str:
        """Resolve model deployment with consistent priority: explicit > function > default.

        This is the single source of truth for model resolution, used by both
        _get_client (routing) and trace recording (telemetry) to ensure they
        always report the same deployment.

        Priority order:
        1. Explicit model parameter (caller override)
        2. Function-specific model (from function_models)
        3. Global default model
        """
        return (
            model
            or self._function_models.get(function_id)
            or self._default_model
        )

    def _get_client(
        self,
        model: str = None,
        function_id: str | None = None,
    ):
        """Return a cached chat client for the given model and provider.

        Model resolution (first match wins):
        1. Explicit model parameter
        2. Function-specific model (from function_models)
        3. Default model

        Provider resolution (first match wins):
        1. Function-specific provider (from function_llms)
        2. Active context provider
        3. Default provider
        """
        deployment = self._resolve_model_deployment(model, function_id)
        llm = (
            self._function_llms.get(function_id)
            or self._active_llm.get()
            or self._llm
        )
        cache_key = (
            llm.provider,
            llm.endpoint or '',
            deployment,
        )
        if cache_key not in self._clients:
            logger.info(
                "Creating chat client provider=%s model=%s function_id=%s",
                llm.provider, deployment, function_id or "default",
            )
            self._clients[cache_key] = create_async_chat_client(
                deployment, llm,
            )
        return self._clients[cache_key]

    def set_llm_config(self, llm: LlmConfig) -> None:
        """Select the provider credentials used by subsequent agent calls."""
        self._active_llm.set(llm)

    def set_function_llms(self, values: Dict[str, LlmConfig]) -> None:
        """Replace per-function provider configurations after a live reload."""
        self._function_llms = {
            k: self._normalize_llm_config(v) for k, v in values.items()
        }

    def set_function_models(self, values: Dict[str, str]) -> None:
        """Replace per-function model deployments after a live reload."""
        self._function_models = dict(values)

    @property
    def client(self):
        """Backward-compatible accessor — returns the default model client."""
        return self._get_client()

    def _get_skills_provider(self, skill_names: list) -> "SkillsProvider | None":
        """Get or create a cached SkillsProvider for the given skill subdirectories."""
        if not self._skills_dir.exists():
            return None
        cache_key = ",".join(sorted(skill_names))
        if cache_key not in self._skills_providers:
            paths = [
                str(self._skills_dir / name)
                for name in skill_names
                if (self._skills_dir / name).exists()
            ]
            if not paths:
                return None
            self._skills_providers[cache_key] = SkillsProvider.from_paths(
                skill_paths=paths,
            )
        return self._skills_providers[cache_key]

    # Category-to-skill mapping for watchlist agents
    _CATEGORY_SKILL_MAP = {
        "covered_call": {
            "aristocrat": "cc-aristocrat",
            "rising star": "cc-rising-star",
            "compounder": "cc-compounder",
            "high yield": "cc-high-yield",
            "balanced": "cc-balanced",
        },
        "cash_secured_put": {
            "aristocrat": "csp-aristocrat",
            "rising star": "csp-rising-star",
            "compounder": "csp-compounder",
            "high yield": "csp-high-yield",
            "balanced": "csp-balanced",
        },
    }

    def _resolve_category_skill(self, agent_type: str, category: str | None) -> str | None:
        """Resolve the category-specific skill name for a given agent type."""
        type_map = self._CATEGORY_SKILL_MAP.get(agent_type)
        if not type_map:
            return None
        # Normalised through category_params.normalize_category (Danny's
        # 2026-08-29 Best Options design, F9): the canonical form is
        # underscore ("high_yield"), so it is converted back to this map's
        # own space-form keys ("high yield") rather than restructuring the
        # map itself — normaliser fixed, no cross-agent refactor stacked on.
        cat_key = normalize_category(category).replace("_", " ")
        skill_name = type_map.get(cat_key, type_map.get("balanced"))
        # Verify the skill directory exists
        if skill_name and (self._skills_dir / skill_name).exists():
            return skill_name
        return None

    # Category delta ranges for roll target alignment
    _CATEGORY_DELTA_RANGES = {
        "call": {
            "aristocrat":   (0.20, 0.30),
            "compounder":   (0.15, 0.25),
            "rising star":  (0.10, 0.20),
            "high yield":   (0.25, 0.35),
            "balanced":     (0.20, 0.30),
        },
        "put": {
            "aristocrat":   (0.25, 0.35),
            "compounder":   (0.20, 0.30),
            "rising star":  (0.15, 0.25),
            "high yield":   (0.25, 0.35),
            "balanced":     (0.20, 0.30),
        },
    }

    @classmethod
    def _get_category_delta_context(cls, position_type: str, category: str | None) -> str:
        """Build a category-aware delta guidance block for roll agents."""
        # Same F9 normaliser fix as `_resolve_category_skill` — converted
        # back to this map's own space-form keys.
        cat_key = normalize_category(category).replace("_", " ")
        type_key = position_type.lower()
        ranges = cls._CATEGORY_DELTA_RANGES.get(type_key, {})
        delta_range = ranges.get(cat_key, ranges.get("balanced", (0.20, 0.30)))
        cat_label = (category or "Balanced").replace("_", " ").title()
        return (
            f"\nCATEGORY-AWARE DELTA TARGETS:\n"
            f"This stock is categorized as **{cat_label}**. "
            f"When selecting roll targets, prefer |delta| {delta_range[0]:.2f}–{delta_range[1]:.2f} "
            f"(aligned with the entry parameters used when this position was opened). "
            f"These replace the generic 0.25–0.30 delta guidance. "
            f"All other roll economics rules (premium-first policy, tier thresholds, "
            f"earnings constraints, DTE ≤ 45) remain unchanged.\n"
        )

    # ── Options chain formatting ────────────────────────────────────────

    @staticmethod
    def _format_options_chain(raw_chain: str, symbol: str, current_strike: float = None, option_type: str = None) -> str:
        """Format options chain data for agent consumption.

        The yfinance provider returns already-structured JSON. Parse it,
        apply the agent-facing normalization boundary, then apply filters.
        """
        try:
            structured = json.loads(raw_chain) if isinstance(raw_chain, str) else raw_chain
        except (json.JSONDecodeError, TypeError):
            structured = {"calls": {}, "puts": {}}

        if structured.get("calls") or structured.get("puts"):
            # Agent-prompt seam (Danny's zero-free decision §2.2/§4): every
            # contract is normalized through the frozen `to_agent_view`
            # boundary *before* any filter runs, so a raw provider zero
            # (bid=0.0, etc.) is never what an agent's delta filter/prompt
            # sees. `filter_options_chain_by_delta` already requires
            # `delta is not None`, so a nulled Greek is safely excluded
            # from candidate selection with no special-casing needed here.
            from src.options_chain_cache import apply_agent_view
            structured = apply_agent_view(structured)

            if option_type:
                structured = filter_options_chain_by_type(structured, option_type)
            if current_strike is not None:
                structured = filter_options_chain_for_position(structured, current_strike, option_type)
            structured = filter_options_chain_by_delta(structured)

            # Sanity check: a null bid is now the *expected* representation
            # of "no usable market" (§2.4) — not itself anomalous — so this
            # stays a ratio-based signal for a provider-wide outage, not an
            # alarm on any single contract.
            null_bid_count = 0
            total_count = 0
            for side in ("calls", "puts"):
                for _exp, strikes in structured.get(side, {}).items():
                    for _sk, contract in strikes.items():
                        total_count += 1
                        if contract.get("bid") is None:
                            null_bid_count += 1
            if null_bid_count > 0:
                logger.warning(
                    "Options chain for %s: %d/%d contracts have no usable bid "
                    "— this can be normal (no market/no trades this cycle) "
                    "and is not itself a data outage; consult "
                    "_meta.field_status per contract.",
                    symbol, null_bid_count, total_count,
                )

            return (
                OPTIONS_CHAIN_SCHEMA_DESCRIPTION + "\n"
                + json.dumps(structured, indent=2)
            )
        logger.warning(
            "Options chain for %s: empty calls/puts — "
            "falling back to raw text (%d chars).",
            symbol, len(raw_chain) if raw_chain else 0,
        )
        return raw_chain

    @staticmethod
    def _format_current_contract_chain(
        raw_chain: str,
        symbol: str,
        current_strike: float,
        expiration: str,
        option_type: str,
    ) -> str:
        """Extract only the current contract from the options chain.

        Returns the chain schema description plus a minimal JSON containing
        just the single strike/expiration being monitored.  This gives
        Phase 1 (assessment) the delta, IV, gamma, theta etc. for the
        current position without the full chain noise.
        """
        try:
            structured = json.loads(raw_chain) if isinstance(raw_chain, str) else raw_chain
        except (json.JSONDecodeError, TypeError):
            structured = {"calls": {}, "puts": {}}

        # Agent-prompt seam (Danny's zero-free decision §2.2/§4): normalize
        # the whole chain *before* extracting the single held contract, so
        # it inherits already-nulled quote/Greek fields rather than the
        # raw provider values. `executable_buyback_ask(None)` and
        # `executable_buyback_ask(0.0)` are equivalent (both unusable), so
        # this is safe regardless of whether `ask` was a genuine 0.0 or
        # already-null.
        from src.options_chain_cache import apply_agent_view
        structured = apply_agent_view(structured)

        bucket_key = "calls" if option_type == "call" else "puts"
        exp_key = expiration.replace("-", "")
        contract = get_contract(
            structured, current_strike, expiration, option_type,
        )
        buyback_ask = executable_buyback_ask(
            contract.get("ask") if contract else None
        )
        buyback_available = buyback_ask is not None

        strike_key = str(current_strike)
        contract_view = None
        if contract is not None:
            contract_view = dict(contract)
            contract_view["ask"] = buyback_ask
            contract_view["executable_buyback_ask"] = buyback_ask
            contract_view["buyback_available"] = buyback_available
            contract_view["incomplete_data"] = not buyback_available

        minimal_chain = {
            "symbol": structured.get("symbol", symbol),
            "timestamp": structured.get("timestamp", ""),
            "current_position": {
                "strike": current_strike,
                "expiration": expiration,
                "type": option_type,
                "buyback_cost": buyback_ask,
                "buyback_available": buyback_available,
                "incomplete_data": not buyback_available,
            },
            bucket_key: (
                {exp_key: {strike_key: contract_view}}
                if contract_view is not None
                else {}
            ),
        }
        return (
            OPTIONS_CHAIN_SCHEMA_DESCRIPTION + "\n"
            + json.dumps(minimal_chain, indent=2)
        )

    @staticmethod
    def _is_profit_only_handoff(data: Optional[Dict]) -> bool:
        """Return True when a Phase 1 handoff exists only to optimize profit."""
        if not isinstance(data, dict):
            return False
        if (
            data.get("close_for_profit_recommended") is not True
            or data.get("profit_optimization_gate") != "eligible"
        ):
            return False

        earnings = data.get("earnings_analysis") or {}
        earnings_result = str(
            earnings.get("earnings_gate_result") or ""
        ).upper()
        if earnings_result in _FORCED_ROLL_EARNINGS_RESULTS:
            return False

        assignment_risk = str(data.get("assignment_risk") or "").lower()
        if assignment_risk in {"high", "critical"}:
            return False
        if str(data.get("moneyness") or "").upper() == "ITM":
            return False
        try:
            delta = abs(float(data.get("delta")))
        except (TypeError, ValueError):
            delta = None
        if delta is not None and math.isfinite(delta) and delta > 0.50:
            return False

        raw_flags = data.get("risk_flags")
        flags = {
            str(flag)
            for flag in raw_flags
        } if isinstance(raw_flags, list) else set()
        return flags.issubset(_PROFIT_ONLY_RISK_FLAGS)

    @staticmethod
    def _sanitize_quote_dependent_prose(reason) -> str:
        """Replace stale quote-derived percentages while retaining risk prose."""
        text = str(reason or "").strip()
        if not text:
            return ""
        text = re.sub(
            r"(?i)\b(P&L|profit(?:\s+level)?|captured)\s*"
            r"(?:is|:|=|of)?\s*[+-]?\d+(?:\.\d+)?%",
            lambda match: f"{match.group(1)} N/A",
            text,
        )
        text = re.sub(
            r"(?i)\bprofit target reached\s*(?:\([^)]*\))?\s*[.;:]?\s*",
            "",
            text,
        )
        text = re.sub(
            r"(?i)\bbuyback cost(?:\s*\(ask\))?\s*(?::|is|=)?\s*"
            r"\$?[+-]?\d+(?:\.\d+)?",
            "Buyback cost N/A",
            text,
        )
        text = re.sub(
            r"(?i)\$?[+-]?\d+(?:\.\d+)?\s+buyback\b",
            "buyback N/A",
            text,
        )
        text = re.sub(
            r"(?i)\b[+-]?\d+(?:\.\d+)?%\s+"
            r"(?:profit(?:\s+captured)?|captured|fully\s+realized)\b",
            "profit N/A",
            text,
        )
        text = re.sub(
            r"(?i)\bfully\s+realized\b",
            "realization unconfirmed",
            text,
        )
        return re.sub(r"\s{2,}", " ", text).strip(" ;")

    @staticmethod
    def _apply_buyback_quote_state(
        data: Optional[Dict],
        buyback_ask: float | None,
        *,
        force_wait: bool = False,
        fallback_reason: str = "",
    ) -> Optional[Dict]:
        """Attach executable quote state and deterministically degrade if absent."""
        if data is None:
            return None
        result = dict(data)
        if buyback_ask is not None:
            result["buyback_ask"] = buyback_ask
            result["buyback_per_share"] = buyback_ask
            result["buyback_available"] = True
            result["incomplete_data"] = False
            raw_flags = result.get("risk_flags")
            if isinstance(raw_flags, list):
                result["risk_flags"] = [
                    str(flag)
                    for flag in raw_flags
                    if str(flag) != "incomplete_data"
                ]
            return result

        raw_flags = result.get("risk_flags")
        flags = [
            str(flag)
            for flag in raw_flags
        ] if isinstance(raw_flags, list) else []
        flags = [
            flag for flag in flags
            if flag not in _QUOTE_DEPENDENT_RISK_FLAGS
        ]
        if "incomplete_data" not in flags:
            flags.append("incomplete_data")

        quote_reason = (
            "Executable buyback ask is unavailable; buyback cost, short-call "
            "P&L, and CLOSE/ROLL economics are N/A. Waiting for a valid ask."
        )
        primary_reason = AgentRunner._sanitize_quote_dependent_prose(
            result.get("reason")
        ).replace(quote_reason, "").strip()
        preserved_reason = AgentRunner._sanitize_quote_dependent_prose(
            fallback_reason
        ).replace(quote_reason, "").strip()
        if preserved_reason and preserved_reason not in primary_reason:
            primary_reason = (
                f"{primary_reason} Risk assessment: {preserved_reason}"
                if primary_reason
                else preserved_reason
            )

        result.update({
            "buyback_ask": None,
            "buyback_cost": None,
            "buyback_per_share": None,
            "buyback_available": False,
            "incomplete_data": True,
            "close_for_profit": False,
            "close_for_profit_recommended": False,
            "profit_level_pct": None,
            "profit_optimization_gate": None,
            "profit_target_reached": False,
            "pct_captured": None,
            "pnl_pct": None,
            "risk_flags": flags,
            "reason": f"{primary_reason} {quote_reason}".strip(),
        })

        if force_wait:
            symbol = result.get("symbol") or ""
            result.update({
                "activity": "WAIT",
                "action_needed": None,
                "new_strike": None,
                "new_expiration": None,
                "estimated_roll_cost": None,
                "roll_economics": {
                    "buyback_cost": None,
                    "new_premium": None,
                    "net_credit": None,
                    "roll_tier": None,
                    "buyback_available": False,
                    "incomplete_data": True,
                },
                "is_alert": False,
                "waiting_for": "a positive finite executable ask",
                "summary": (
                    f"SUMMARY: {symbol} | WAIT open call | "
                    "Buyback N/A | P&L N/A | incomplete data"
                ),
            })
        return result

    # ── JSON / SUMMARY extraction ──────────────────────────────────────

    @staticmethod
    def _try_extract_json(response_text: str) -> Optional[Dict]:
        """Try to parse a JSON activity block from the agent response.

        Looks for fenced ```json blocks first, then falls back to finding a
        raw JSON object that contains an ``"activity"`` key.
        """
        # 1. Fenced code block: ```json ... ```
        fenced = re.findall(r'```json\s*\n(.*?)```', response_text, re.DOTALL)
        for block in fenced:
            block = block.strip()
            try:
                data = json.loads(block)
                if isinstance(data, dict) and "activity" in data:
                    return data
            except json.JSONDecodeError:
                continue

        # 2. Raw JSON object containing "activity"
        for match in re.finditer(r'\{[^{}]*"activity"\s*:', response_text):
            start = match.start()
            depth = 0
            for i in range(start, len(response_text)):
                if response_text[i] == '{':
                    depth += 1
                elif response_text[i] == '}':
                    depth -= 1
                    if depth == 0:
                        candidate = response_text[start:i + 1]
                        try:
                            data = json.loads(candidate)
                            if isinstance(data, dict) and "activity" in data:
                                return data
                        except json.JSONDecodeError:
                            break

        return None

    @staticmethod
    def _extract_summary_line(response_text: str) -> Optional[str]:
        """Extract the SUMMARY: line from the agent response."""
        for line in response_text.split('\n'):
            stripped = line.strip()
            if stripped.startswith("SUMMARY:"):
                return stripped
        return None

    @staticmethod
    def _try_extract_any_json_object(response_text: str) -> Optional[Dict]:
        """Try to parse the first JSON object from a response."""
        if not response_text:
            return None

        candidates = [(response_text or "").strip()]
        fenced = re.findall(r'```json\s*\n(.*?)```', response_text, re.DOTALL)
        candidates.extend(block.strip() for block in fenced if block.strip())

        start = response_text.find("{")
        end = response_text.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidates.append(response_text[start:end + 1].strip())

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    def _extract_activity_line(self, symbol: str, response_text: str) -> Tuple[str, Optional[Dict]]:
        """Extract a concise activity line and optional JSON from the response.

        Returns:
            (summary_line, json_data) — json_data is None when the agent used
            the legacy pipe-delimited format.
        """
        ticker = symbol.split('-', 1)[1] if '-' in symbol else symbol

        # Try structured JSON format first
        json_data = self._try_extract_json(response_text)
        if json_data is not None:
            summary = self._extract_summary_line(response_text)
            if summary:
                return summary, json_data
            # Build a SUMMARY from the JSON fields
            activity = json_data.get("activity", "WAIT")
            agent_type = json_data.get("agent", "covered_call").replace("_", " ")
            if activity == "SELL":
                strike = json_data.get("strike", "?")
                exp = json_data.get("expiration", "?")
                iv = json_data.get("iv", "?")
                premium = json_data.get("premium", "?")
                premium_pct = json_data.get("premium_pct", "?")
                summary = (
                    f"SUMMARY: {ticker} | SELL {agent_type} | "
                    f"Strike ${strike} exp {exp} | IV {iv}% | "
                    f"Premium ${premium} ({premium_pct}%)"
                )
            if activity in ("BUY", "STRONG_BUY", "ACCUMULATE"):
                price = json_data.get("underlying_price", "?")
                entry_zone = json_data.get("entry_zone", "?")
                score = json_data.get("score", "?")
                reason_short = (json_data.get("reason") or "")[:80]
                summary = (
                    f"SUMMARY: {ticker} | {activity} {agent_type} | Price ${price} | "
                    f"Score {score} | Entry {entry_zone} | {reason_short}"
                )
            else:
                iv = json_data.get("iv", "?")
                reason_short = (json_data.get("reason") or "")[:80]
                waiting = json_data.get("waiting_for") or ""
                summary = (
                    f"SUMMARY: {ticker} | {activity} | IV {iv}% "
                    f"{reason_short} | Waiting for: {waiting}"
                )
            return summary, json_data

        # Fallback: legacy pipe-delimited line
        _bt_keywords = ('SELL', 'BUY', 'WAIT', 'ACCUMULATE', 'UNFAVORABLE', 'AVOID')
        for line in response_text.split('\n'):
            upper_line = line.upper()
            if ticker in line and any(kw in upper_line for kw in _bt_keywords):
                return line.strip(), None

        # Last resort: synthesise a summary
        upper_text = response_text.upper()
        if "STRONG_BUY" in upper_text:
            activity = "STRONG_BUY"
        elif "ACCUMULATE" in upper_text:
            activity = "ACCUMULATE"
        elif "BUY" in upper_text:
            activity = "BUY"
        elif "AVOID" in upper_text:
            activity = "AVOID"
        elif "UNFAVORABLE" in upper_text:
            activity = "UNFAVORABLE"
        elif "SELL" in upper_text and "CLEAR SELL ALERT" in upper_text:
            activity = "SELL"
        else:
            activity = "WAIT"
        reason = response_text[:100].replace('\n', ' ').strip()
        return f"{ticker} | ACTIVITY: {activity} | Reason: {reason}", None

    # ------------------------------------------------------------------
    # Premium validation against actual chain data
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_premium_against_chain(
        json_data: Optional[Dict],
        raw_chain: str,
        symbol: str,
        agent_type: str,
    ) -> Optional[Dict]:
        """Cross-check the agent's reported premium against the actual chain data.

        If the agent reported a strike + expiration + premium, look up the actual
        bid in the parsed chain. If they don't match, correct the premium and
        log a warning. Returns the corrected json_data (or original if valid).
        """
        if json_data is None:
            return json_data

        try:
            activity = str(json_data.get("activity", "")).upper().strip()

            # Determine if this is a roll action
            is_roll = activity in VALID_ROLL_ACTIONS

            # For watchlist agents: only validate SELL activities
            if not is_roll and activity != "SELL":
                return json_data

            # Determine bucket key based on agent type
            _put_types = {"cash_secured_put", "open_put", "open_put_monitor"}
            _call_types = {"covered_call", "open_call", "open_call_monitor"}
            if agent_type in _put_types:
                bucket_key = "puts"
            elif agent_type in _call_types:
                bucket_key = "calls"
            else:
                logger.debug(
                    "Premium validation: unknown agent_type '%s' for %s — skipping",
                    agent_type, symbol,
                )
                return json_data

            try:
                structured = json.loads(raw_chain) if isinstance(raw_chain, str) else raw_chain
            except (json.JSONDecodeError, TypeError):
                structured = {"calls": {}, "puts": {}}
            bucket = structured.get(bucket_key, {})
            if not bucket:
                logger.debug(
                    "Premium validation: no %s data in chain for %s — skipping",
                    bucket_key, symbol,
                )
                return json_data

            # --- Validate primary premium (SELL or new leg of ROLL) ---
            if is_roll:
                strike_val = json_data.get("new_strike")
                exp_val = json_data.get("new_expiration")
                premium_val = json_data.get("new_premium")
                # Also check inside roll_economics
                re_block = json_data.get("roll_economics")
                if isinstance(re_block, dict):
                    if premium_val is None:
                        premium_val = re_block.get("new_premium")
            else:
                strike_val = json_data.get("strike")
                exp_val = json_data.get("expiration")
                premium_val = json_data.get("premium")

            if strike_val is not None and exp_val is not None and premium_val is not None:
                json_data = AgentRunner._validate_single_premium(
                    json_data, bucket, bucket_key,
                    strike_val, exp_val, premium_val,
                    symbol, is_roll=is_roll, field_prefix="new_" if is_roll else "",
                )

            # --- For rolls, also validate buyback cost (ask of current contract) ---
            if is_roll:
                re_block = json_data.get("roll_economics")
                if isinstance(re_block, dict):
                    bb_cost = re_block.get("buyback_cost")
                    cur_strike = json_data.get("current_strike")
                    cur_exp = json_data.get("current_expiration")
                    if bb_cost is not None and cur_strike is not None and cur_exp is not None:
                        json_data = AgentRunner._validate_buyback_cost(
                            json_data, bucket, bucket_key,
                            cur_strike, cur_exp, bb_cost, symbol,
                        )

        except Exception:
            logger.debug(
                "Premium validation error for %s — skipping:\n%s",
                symbol, traceback.format_exc(),
            )

        return json_data

    @staticmethod
    def _validate_single_premium(
        json_data: Dict,
        bucket: Dict,
        bucket_key: str,
        strike_val,
        exp_val,
        premium_val,
        symbol: str,
        is_roll: bool = False,
        field_prefix: str = "",
    ) -> Dict:
        """Validate a single premium value against chain data."""
        exp_key = str(exp_val).replace("-", "")
        exp_data = bucket.get(exp_key)
        if exp_data is None:
            logger.warning(
                "Premium validation: expiration %s not found in %s chain for %s — cannot verify",
                exp_key, bucket_key, symbol,
            )
            return json_data

        # Try multiple strike key formats
        strike_float = float(strike_val)
        strike_keys = [
            str(strike_float),
            f"{strike_float:.1f}",
            f"{strike_float:.2f}",
        ]
        contract = None
        matched_key = None
        for sk in strike_keys:
            if sk in exp_data:
                contract = exp_data[sk]
                matched_key = sk
                break

        if contract is None:
            logger.warning(
                "Premium validation: strike %s not found in %s[%s] for %s — cannot verify",
                strike_val, bucket_key, exp_key, symbol,
            )
            return json_data

        actual_bid = contract.get("bid")
        if actual_bid is None:
            return json_data

        try:
            reported = float(premium_val)
            actual = float(actual_bid)
        except (TypeError, ValueError):
            return json_data

        if abs(reported - actual) <= 0.02:
            logger.debug(
                "Premium validation OK for %s: %s[%s][%s] bid=$%.2f matches reported $%.2f",
                symbol, bucket_key, exp_key, matched_key, actual, reported,
            )
            return json_data

        # Mismatch — correct it
        logger.warning(
            "Premium mismatch for %s: agent reported $%.2f but chain shows $%.2f "
            "for %s['%s']['%s']. Correcting.",
            symbol, reported, actual, bucket_key, exp_key, matched_key,
        )

        if is_roll:
            json_data["new_premium"] = actual
            re_block = json_data.get("roll_economics")
            if isinstance(re_block, dict):
                re_block["new_premium"] = actual
                # Recalculate net credit if buyback_cost exists
                bb = re_block.get("buyback_cost")
                if bb is not None:
                    try:
                        re_block["net_credit"] = round(actual - float(bb), 2)
                    except (TypeError, ValueError):
                        pass
        else:
            json_data["premium"] = actual
            # Recalculate premium_pct
            try:
                if bucket_key == "puts":
                    json_data["premium_pct"] = round(
                        (actual / strike_float) * 100, 2
                    )
                else:
                    underlying = json_data.get("underlying_price")
                    if underlying is not None:
                        json_data["premium_pct"] = round(
                            (actual / float(underlying)) * 100, 2
                        )
            except (TypeError, ValueError, ZeroDivisionError):
                pass

        json_data["premium_corrected"] = True

        # Also correct delta if chain has a different value
        chain_delta = contract.get("delta")
        if chain_delta is not None:
            reported_delta = json_data.get("delta")
            if reported_delta is not None:
                try:
                    if abs(float(reported_delta) - float(chain_delta)) > 0.01:
                        logger.warning(
                            "Delta mismatch for %s: agent reported %s but chain shows %s. Correcting.",
                            symbol, reported_delta, chain_delta,
                        )
                        json_data["delta"] = float(chain_delta)
                except (TypeError, ValueError):
                    pass

        return json_data

    @staticmethod
    def _validate_buyback_cost(
        json_data: Dict,
        bucket: Dict,
        bucket_key: str,
        cur_strike,
        cur_exp,
        buyback_cost,
        symbol: str,
    ) -> Dict:
        """Validate buyback cost (ask price of current contract) against chain."""
        exp_key = str(cur_exp).replace("-", "")
        exp_data = bucket.get(exp_key)
        if exp_data is None:
            return json_data

        strike_float = float(cur_strike)
        strike_keys = [str(strike_float), f"{strike_float:.1f}", f"{strike_float:.2f}"]
        contract = None
        for sk in strike_keys:
            if sk in exp_data:
                contract = exp_data[sk]
                break

        if contract is None:
            return json_data

        actual = executable_buyback_ask(contract.get("ask"))
        if actual is None:
            return AgentRunner._apply_buyback_quote_state(
                json_data, None,
            ) or json_data

        try:
            reported = float(buyback_cost)
        except (TypeError, ValueError):
            return json_data

        if abs(reported - actual) <= 0.02:
            return json_data

        logger.warning(
            "Buyback cost mismatch for %s: agent reported $%.2f but chain shows ask $%.2f "
            "for %s['%s']. Correcting.",
            symbol, reported, actual, bucket_key, exp_key,
        )

        re_block = json_data.get("roll_economics")
        if isinstance(re_block, dict):
            re_block["buyback_cost"] = actual
            # Recalculate net credit
            new_prem = re_block.get("new_premium")
            if new_prem is not None:
                try:
                    re_block["net_credit"] = round(float(new_prem) - actual, 2)
                except (TypeError, ValueError):
                    pass
        json_data["premium_corrected"] = True

        return json_data

    # Activities that are NOT alerts (non-actionable states).
    # UNFAVORABLE and AVOID are non-alert per the six-state buy-tracker
    # redesign (danny-buy-tracker-state-redesign.md §G): they signal poor
    # entry timing but never require immediate action.
    _NON_ALERT_ACTIVITIES = frozenset({
        "WAIT", "HOLD", "DO_NOTHING", "DOING_NOTHING", "SKIPPED",
        "UNFAVORABLE", "AVOID",
    })

    # Roll activities that trigger alerts (position monitors)
    _ROLL_ACTIVITIES = frozenset({
        "ROLL_UP", "ROLL_DOWN", "ROLL_OUT",
        "ROLL_UP_AND_OUT", "ROLL_DOWN_AND_OUT", "CLOSE",
    })

    def _is_alert(self, response_text: str, json_data: Optional[Dict] = None) -> bool:
        """Check if response indicates an alert.

        Rule: Anything that is NOT wait, hold, doing nothing, or skipped is an alert.
        This includes SELL, ROLL_*, CLOSE, and any other action-oriented activities.
        """
        if json_data is not None:
            activity = json_data.get("activity", "").upper().strip()
            if activity:
                # If activity is NOT in the non-alert list, it's an alert
                return activity not in self._NON_ALERT_ACTIVITIES

        # Fallback text check - look for non-alert keywords
        upper = response_text.upper()
        # Check if it explicitly states a non-alert activity
        for non_alert in self._NON_ALERT_ACTIVITIES:
            if f"ACTIVITY: {non_alert}" in upper or f'"activity": "{non_alert}"' in upper.replace(" ", ""):
                return False

        # If we find any activity indicator but no non-alert match, assume it's an alert
        if "ACTIVITY:" in upper or '"activity"' in upper:
            return True

        # Legacy fallback: check for explicit alert indicators
        return "CLEAR SELL ALERT" in upper or "🚨" in response_text or "ALERT: SELL" in upper

    def _extract_alert_enrichment(self, json_data: Optional[Dict]) -> Dict:
        """Extract alert-specific enrichment fields (confidence, risk_flags).

        Returns a dict with only alert-enrichment fields present in json_data.
        Per Danny's unified schema: alerts are activities with is_alert=true
        and these additional fields merged in.
        """
        enrichment = {}
        if json_data is not None:
            if "confidence" in json_data:
                enrichment["confidence"] = json_data["confidence"]
            if "risk_flags" in json_data:
                enrichment["risk_flags"] = json_data["risk_flags"]
        return enrichment

    def _build_enrichment_block(self, symbol: str, cosmos) -> str:
        """Build an agent-readable block with the symbol's current enrichment
        (momentum, tech-timing, entry tag, DGI quality) plus a tech-timing
        trend derived from the rolling 90-day history.

        Returns an empty string when enrichment is unavailable. Best-effort:
        never raises.
        """
        try:
            symbol_doc = cosmos.get_symbol(symbol) or {}
            enrichment = symbol_doc.get("enrichment") or {}
            if not enrichment:
                return ""

            tech_timing = (enrichment.get("technicals") or {}).get("score")
            momentum = enrichment.get("momentum")
            entry_tag = enrichment.get("entry_tag")
            dgi = enrichment.get("quality_score")

            lines = []
            if tech_timing is not None:
                lines.append(f"- Tech Timing score: {tech_timing}/100")
            if momentum:
                lines.append(f"- Momentum: {momentum}")
            if entry_tag:
                lines.append(f"- Entry tag: {entry_tag}")
            if dgi is not None:
                lines.append(f"- DGI quality score: {dgi}/100")

            trend = self._build_tech_timing_trend(symbol, cosmos)
            if trend:
                lines.append(f"- Tech Timing trend: {trend}")

            if not lines:
                return ""
            return (
                "SYMBOL ENRICHMENT (pre-computed watchlist signals — use as a "
                "confluence cross-check for your decision):\n" + "\n".join(lines)
            )
        except Exception as exc:
            logger.warning("Enrichment block failed for %s: %s", symbol, exc)
            return ""

    def _build_tech_timing_trend(self, symbol: str, cosmos, window_days: int = 30) -> str:
        """Summarize the tech-timing direction over the recent history window.

        Returns e.g. ``"improving (42→68 over 28d)"`` or ``""`` if not enough
        history. Best-effort: never raises.
        """
        try:
            points = cosmos.get_enrichment_history(symbol) or []
            valued = [
                p for p in points
                if p.get("tech_timing") is not None and p.get("date")
            ]
            if len(valued) < 2:
                return ""
            recent = valued[-window_days:] if window_days else valued
            if len(recent) < 2:
                recent = valued[-2:]
            first = recent[0]
            last = recent[-1]
            try:
                start_val = float(first["tech_timing"])
                end_val = float(last["tech_timing"])
            except (TypeError, ValueError):
                return ""
            span_days = self._date_span_days(first.get("date"), last.get("date"))
            delta = end_val - start_val
            if delta >= 5:
                direction = "improving"
            elif delta <= -5:
                direction = "deteriorating"
            else:
                direction = "flat"
            span_txt = f" over {span_days}d" if span_days else ""
            return f"{direction} ({start_val:.0f}\u2192{end_val:.0f}{span_txt})"
        except Exception:
            return ""

    @staticmethod
    def _date_span_days(start: str, end: str) -> Optional[int]:
        """Days between two ISO date strings (YYYY-MM-DD); None if unparseable."""
        try:
            d0 = datetime.strptime(str(start)[:10], "%Y-%m-%d").date()
            d1 = datetime.strptime(str(end)[:10], "%Y-%m-%d").date()
            return (d1 - d0).days or None
        except (ValueError, TypeError):
            return None

    def _build_position_context_section(self, symbol: str, cosmos, data: dict) -> str:
        """Assemble enrichment + IV/HV volatility sections for monitor prompts."""
        sections = []
        enrichment_block = self._build_enrichment_block(symbol, cosmos)
        if enrichment_block:
            sections.append(f"\n--- ENRICHMENT ({symbol}) ---\n{enrichment_block}\n")
        volatility_block = self._volatility_text(data, cosmos.get_next_earnings_date(symbol))
        if volatility_block:
            sections.append(f"\n--- VOLATILITY ({symbol}) ---\n{volatility_block}\n")
        return "".join(sections)

    @staticmethod
    def _volatility_summary(data: dict) -> dict:
        """Parse the JSON volatility summary from fetch_all."""
        raw = (data or {}).get("volatility", "")
        if not raw:
            return {}
        try:
            summary = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            return {}
        return summary if isinstance(summary, dict) else {}

    @staticmethod
    def _volatility_text(data: dict, next_earnings_date: Optional[str] = None) -> str:
        """Format the volatility summary from fetch_all into a prompt block."""
        summary = AgentRunner._volatility_summary(data)
        if not summary:
            return ""
        try:
            return format_volatility_block(summary, next_earnings_date)
        except Exception:
            return ""

    # ── Agent execution tracing (observability) ────────────────────────

    def _get_trace_config(self, cosmos) -> dict:
        """Return the per-agent-type trace enablement map (cached ~60s)."""
        cached = getattr(self, "_trace_cfg_cache", None)
        now = time.time()
        if cached and (now - cached[0]) < 60:
            return cached[1]
        cfg = {}
        try:
            settings = cosmos.get_settings() or {}
            cfg = (settings.get("agent_trace") or {}).get("enabled_types") or {}
        except Exception:
            cfg = {}
        self._trace_cfg_cache = (now, cfg)
        return cfg

    def _trace_enabled(self, cosmos, agent_type: str) -> bool:
        """Whether tracing is enabled for ``agent_type`` (default: enabled)."""
        try:
            cfg = self._get_trace_config(cosmos)
            return bool(cfg.get(agent_type, True))
        except Exception:
            return True

    def _record_trace(self, cosmos, *, agent_type, symbol, system_prompt=None,
                      user_message=None, response_text=None, model=None,
                      skills=None, parsed=None, is_alert=None, phase=None,
                      duration_seconds=None, error=None, extra=None,
                      run_trigger=None, force_alpha=None,
                      run_id=None, parent_trace_id=None) -> Optional[str]:
        """Persist a full agent execution trace (best-effort, never raises).

        Returns the trace document's ``id`` when the write actually
        succeeded, else ``None`` (tracing disabled for this agent_type,
        cosmos unavailable, or the write itself failed) -- callers use
        this to thread ``parent_trace_id`` into a causally-dependent
        child trace without ever pointing at a document that doesn't
        exist.
        """
        try:
            if cosmos is None or not self._trace_enabled(cosmos, agent_type):
                return None
            trace_id = str(uuid4())
            trace = {
                "id": trace_id,
                "agent_type": agent_type,
                "symbol": symbol or "_",
                "model": model,
                "phase": phase,
                "system_prompt": system_prompt,
                "user_message": user_message,
                "response_text": response_text,
                "skills": list(skills) if skills else [],
                "parsed": parsed if isinstance(parsed, dict) else None,
                "is_alert": bool(is_alert) if is_alert is not None else None,
                "duration_seconds": duration_seconds,
                "error": error,
                # Execution-mode provenance (force-alpha design, §10):
                # was this call scheduled (cron) or manually triggered, and
                # did the caller request forced Alpha review?
                "run_trigger": run_trigger,
                "force_alpha": bool(force_alpha) if force_alpha is not None else None,
                # Supervisor/Alpha tracing design (2026-08-29): correlates
                # every trace written during one decision cycle, and links
                # a review trace back to the phase whose decision it audited.
                "run_id": run_id,
                "parent_trace_id": parent_trace_id,
            }
            if isinstance(parsed, dict):
                trace["confidence"] = parsed.get("confidence")
                trace["activity"] = (
                    parsed.get("activity") or parsed.get("action")
                    or parsed.get("decision") or parsed.get("action_needed")
                )
                summ = parsed.get("summary") or parsed.get("reason")
                if summ:
                    trace["activity_summary"] = str(summ)[:300]
            if extra:
                trace["extra"] = extra
            written = cosmos.write_agent_trace(trace)
            return trace_id if written is not None else None
        except Exception as exc:
            logger.debug("Trace record skipped for %s/%s: %s", symbol, agent_type, exc)
            return None

    # ------------------------------------------------------------------
    # Prolonged WAIT detection
    # ------------------------------------------------------------------

    def _detect_prolonged_wait(
        self,
        cosmos: "CosmosDBService",
        symbol: str,
        agent_type: str,
        position_id: str | None = None,
        threshold: int | None = None,
    ) -> bool:
        """Check if the last N activities for this symbol/position were all WAITs.

        Returns True if the most recent ``threshold`` activities are all
        non-alert WAIT decisions (indicating the agent has been passive
        for too long) AND enough WAITs have passed since the last
        supervisor/alpha review (cooldown).  Never raises — returns False on
        any error so the pipeline is never blocked.
        """
        if threshold is None:
            threshold = self.PROLONGED_WAIT_THRESHOLD
        try:
            # Fetch enough activities to check both threshold and cooldown
            fetch_count = threshold + self.SUPERVISOR_COOLDOWN + 5
            recent = cosmos.get_recent_activities(
                symbol=symbol,
                agent_type=agent_type,
                max_entries=fetch_count,
                position_id=position_id,
                include_alerts=True,
            )
            if len(recent) < threshold:
                return False
            # Check that the most recent `threshold` activities are all WAITs
            for act in recent[:threshold]:
                if act.get("error"):
                    return False
                if act.get("is_alert", False):
                    return False
                activity = str(act.get("activity", "")).upper()
                if activity != "WAIT":
                    return False

            # Cooldown: count WAITs since the last DUE (non-forced) alpha
            # review. A forced Alpha run (force_alpha=True while neither an
            # alert nor an already-due prolonged-WAIT triggered it) must be
            # cooldown-neutral — it must never reset/suppress the due
            # prolonged-WAIT cadence (H1, danny-force-alpha-design.md §9).
            # Legacy activities predating this field carry no `alpha_run`
            # and are conservatively treated as NOT forced, so they still
            # break the scan exactly as before — this preserves historical
            # behavior byte-for-byte and can only ever delay a future
            # review, never suppress one.
            waits_since_last_review = 0
            for act in recent:
                if act.get("alpha_view"):
                    alpha_run = act.get("alpha_run")
                    forced = isinstance(alpha_run, dict) and alpha_run.get("forced") is True
                    if not forced:
                        break
                waits_since_last_review += 1
            # If a previous review exists, enforce cooldown
            if waits_since_last_review < len(recent) and waits_since_last_review < self.SUPERVISOR_COOLDOWN:
                return False

            return True
        except Exception:
            logger.debug(
                "Prolonged WAIT check failed for %s/%s — defaulting to False",
                symbol, agent_type, exc_info=True,
            )
            return False

    # ------------------------------------------------------------------
    # Supervisor Agent — post-decision quality audit (Phase 3a)
    # ------------------------------------------------------------------

    async def _run_supervisor_review(
        self,
        activity_payload: dict,
        market_data: str,
        previous_context: str,
        agent_type: str,
        model: str = None,
        *,
        cosmos=None,
        run_id: str = None,
        parent_trace_id: str = None,
    ) -> dict | None:
        """Run a supervisor agent to audit the primary decision.

        Creates a separate agent instance with supervisor instructions.
        Returns the parsed supervisor_view dict, or None on failure.
        The supervisor MUST NEVER block the primary decision flow.

        Full-fidelity execution trace (prompt/raw response/parsed output/
        model/duration/error) is recorded in a ``finally`` block so a
        failure or unparseable response is captured too, not just a
        success (Supervisor/Alpha tracing design, 2026-08-29). Tracing
        itself can never affect the return value -- ``_record_trace`` is
        bulletproof by construction.
        """
        symbol = activity_payload.get("symbol", "?")
        instructions = message = response_text = error = supervisor_data = None
        resolved_model = self._resolve_model_deployment(model, "supervisor")
        start = time.time()
        try:
            activity_str = activity_payload.get("activity", "SELL")
            decision_type = activity_str.upper()

            _AGENT_TYPE_MAP = {
                "open_call_monitor": "open_call",
                "open_put_monitor": "open_put",
            }
            supervisor_agent_type = _AGENT_TYPE_MAP.get(agent_type, agent_type)

            instructions = get_supervisor_instructions(supervisor_agent_type, decision_type)
            if activity_payload.get("roll_alternatives"):
                instructions += "\n\n" + DUAL_ROLL_AUDIT

            message = f"""Audit the following trading decision:

=== DECISION TO AUDIT ===
{json.dumps(activity_payload, indent=2, default=str)}

=== MARKET DATA ===
{market_data}

=== PREVIOUS CONTEXT (decision history) ===
{previous_context}

=== OUTPUT FORMAT ===
{SUPERVISOR_OUTPUT_SCHEMA}

Provide your supervisor audit in the JSON format specified above."""

            agent = Agent(
                client=self._get_client(model, "supervisor"),
                name=f"Supervisor_{agent_type}",
                instructions=instructions,
            )
            result = await agent.run(message)
            response_text = result.text or str(result)

            logger.info(
                "Supervisor review completed for %s — response length=%d",
                symbol, len(response_text),
            )
            logger.debug(
                "Supervisor first 500 chars: %s", response_text[:500],
            )

            # Parse JSON from response
            supervisor_data = None
            for block in re.findall(r'```json\s*\n(.*?)```', response_text, re.DOTALL):
                try:
                    supervisor_data = json.loads(block.strip())
                    break
                except json.JSONDecodeError:
                    continue

            if supervisor_data is None and (
                '"challenge_strength"' in response_text or '"alternative_reviews"' in response_text
            ):
                for i in range(len(response_text)):
                    if response_text[i] == '{':
                        depth = 0
                        for j in range(i, len(response_text)):
                            if response_text[j] == '{':
                                depth += 1
                            elif response_text[j] == '}':
                                depth -= 1
                                if depth == 0:
                                    try:
                                        parsed = json.loads(response_text[i:j + 1])
                                        if "challenge_strength" in parsed or "alternative_reviews" in parsed:
                                            supervisor_data = parsed
                                    except json.JSONDecodeError:
                                        pass
                                    break
                        if supervisor_data is not None:
                            break

            if supervisor_data is None:
                logger.warning("Supervisor returned no parseable JSON")
                error = "no_parseable_json"
                return None

            if activity_payload.get("roll_alternatives"):
                supervisor_data = scope_supervisor_review(supervisor_data, activity_payload)
            required = {"challenge_strength", "counter_arguments", "net_assessment"}
            missing = required - set(supervisor_data.keys())
            if missing:
                logger.warning("Supervisor JSON missing fields: %s", missing)
                error = f"missing_required_fields:{sorted(missing)}"
                return None

            # Derive one_liner if the LLM omitted it
            if "one_liner" not in supervisor_data:
                supervisor_data["one_liner"] = str(
                    supervisor_data.get("net_assessment", "See audit details")
                )[:120]
                logger.info("Supervisor: derived one_liner from net_assessment")

            strength = str(supervisor_data.get("challenge_strength", "")).upper()
            if strength not in ("WEAK", "MODERATE", "STRONG"):
                logger.warning("Supervisor invalid challenge_strength: %s", strength)
                error = f"invalid_challenge_strength:{strength}"
                return None
            supervisor_data["challenge_strength"] = strength

            logger.info(
                "Supervisor audit for %s: strength=%s one_liner=%s",
                symbol,
                strength,
                str(supervisor_data.get("one_liner", ""))[:80],
            )
            return supervisor_data

        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Supervisor review failed for %s — original decision unaffected",
                symbol,
                exc_info=True,
            )
            return None
        finally:
            self._record_trace(
                cosmos,
                agent_type=agent_type,
                symbol=symbol,
                system_prompt=instructions,
                user_message=message,
                response_text=response_text,
                model=resolved_model,
                parsed=supervisor_data if isinstance(supervisor_data, dict) else None,
                phase="supervisor",
                duration_seconds=round(time.time() - start, 2),
                error=error,
                run_id=run_id,
                parent_trace_id=parent_trace_id,
            )

    # ------------------------------------------------------------------
    # Alpha Advisor — aggressive perspective (Phase 3b)
    # ------------------------------------------------------------------

    async def _run_alpha_review(
        self,
        activity_payload: dict,
        market_data: str,
        previous_context: str,
        agent_type: str,
        model: str = None,
        *,
        cosmos=None,
        run_id: str = None,
        parent_trace_id: str = None,
        is_validation_context: bool = False,
        review_chain: dict | None = None,
    ) -> dict | None:
        """Run an alpha advisor agent for aggressive perspective.

        Creates a separate agent instance with alpha advisor instructions.
        Returns the parsed alpha_view dict, or None on failure.
        The alpha advisor MUST NEVER block the primary decision flow.

        Full-fidelity execution trace (prompt/raw response/parsed output/
        model/duration/error) is recorded in a ``finally`` block, mirroring
        `_run_supervisor_review` exactly (Supervisor/Alpha tracing design,
        2026-08-29).
        """
        symbol = activity_payload.get("symbol", "?")
        instructions = message = response_text = error = alpha_data = None
        resolved_model = self._resolve_model_deployment(model, "alpha")
        start = time.time()
        try:
            activity_str = activity_payload.get("activity", "SELL")
            decision_type = activity_str.upper()

            _AGENT_TYPE_MAP = {
                "open_call_monitor": "open_call",
                "open_put_monitor": "open_put",
            }
            alpha_agent_type = _AGENT_TYPE_MAP.get(agent_type, agent_type)

            playbook_decision = (
                "NOT_NOW"
                if is_validation_context and decision_type == "WAIT"
                else decision_type
            )
            instructions = get_alpha_instructions(alpha_agent_type, playbook_decision)
            if activity_payload.get("roll_alternatives"):
                instructions += "\n\n" + DUAL_ROLL_COMPARISON

            # Append validation context addendum if in validation mode
            if is_validation_context:
                from .alpha_instructions import VALIDATION_CONTEXT_ADDENDUM
                instructions = instructions + "\n\n" + VALIDATION_CONTEXT_ADDENDUM

            output_schema = ALPHA_OUTPUT_SCHEMA
            if activity_payload.get("roll_alternatives"):
                from copy import deepcopy
                output_schema = deepcopy(ALPHA_OUTPUT_SCHEMA)
                output_schema["properties"]["alternative"]["required"] = []

            message = f"""Provide an aggressive alternative perspective on this decision:

=== DECISION TO REVIEW ===
{json.dumps(activity_payload, indent=2, default=str)}

=== MARKET DATA ===
{market_data}

=== PREVIOUS CONTEXT (decision history) ===
{previous_context}

=== OUTPUT FORMAT ===
{json.dumps(output_schema, indent=2)}

Provide your alpha advisor analysis in the JSON format specified above."""

            agent = Agent(
                client=self._get_client(model, "alpha"),
                name=f"Alpha_{agent_type}",
                instructions=instructions,
            )
            result = await agent.run(message)
            response_text = result.text or str(result)

            logger.info(
                "Alpha review completed for %s — response length=%d",
                symbol, len(response_text),
            )
            logger.debug(
                "Alpha first 500 chars: %s", response_text[:500],
            )

            # Parse JSON from response
            alpha_data = None
            for block in re.findall(r'```(?:json)?\s*\n(.*?)```', response_text, re.DOTALL):
                try:
                    alpha_data = json.loads(block.strip())
                    break
                except json.JSONDecodeError:
                    continue

            if alpha_data is None and (
                'opportunity_strength' in response_text or 'preferred_alternative_id' in response_text
            ):
                for i in range(len(response_text)):
                    if response_text[i] == '{':
                        depth = 0
                        for j in range(i, len(response_text)):
                            if response_text[j] == '{':
                                depth += 1
                            elif response_text[j] == '}':
                                depth -= 1
                                if depth == 0:
                                    candidate = response_text[i:j + 1]
                                    try:
                                        parsed = json.loads(candidate)
                                        if "opportunity_strength" in parsed or "preferred_alternative_id" in parsed:
                                            alpha_data = parsed
                                    except json.JSONDecodeError:
                                        # Try fixing single quotes → double quotes
                                        try:
                                            fixed = candidate.replace("'", '"')
                                            parsed = json.loads(fixed)
                                            if "opportunity_strength" in parsed:
                                                alpha_data = parsed
                                                logger.info("Alpha: parsed after single-quote fix")
                                        except json.JSONDecodeError:
                                            pass
                                    break
                        if alpha_data is not None:
                            break

            if alpha_data is None:
                logger.warning(
                    "Alpha Advisor returned no parseable JSON. "
                    "First 800 chars: %s", response_text[:800],
                )
                error = "no_parseable_json"
                return None

            if activity_payload.get("roll_alternatives"):
                alpha_data = scope_alpha_review(alpha_data, activity_payload, chain=review_chain)
            required = {"opportunity_strength", "alternative", "relaxed_parameter"}
            missing = required - set(alpha_data.keys())
            if missing:
                logger.warning("Alpha Advisor JSON missing fields: %s", missing)
                # Backwards-compat: fill defaults for new fields if missing
                if "relaxed_parameter" in missing:
                    alpha_data["relaxed_parameter"] = "none"
                    alpha_data.setdefault("parameter_detail", "")
                    missing.discard("relaxed_parameter")
                if missing:
                    error = f"missing_required_fields:{sorted(missing)}"
                    return None

            # Derive one_liner if the LLM omitted it
            if "one_liner" not in alpha_data:
                alt = alpha_data.get("alternative", {})
                alpha_data["one_liner"] = str(
                    alt.get("action", "See alternative details")
                )[:120]
                logger.info("Alpha Advisor: derived one_liner from alternative.action")

            strength = str(alpha_data.get("opportunity_strength", "")).upper()
            if strength not in ("NONE", "MODERATE", "STRONG"):
                logger.warning("Alpha Advisor invalid opportunity_strength: %s", strength)
                error = f"invalid_opportunity_strength:{strength}"
                return None
            alpha_data["opportunity_strength"] = strength

            logger.info(
                "Alpha Advisor for %s: opportunity=%s relaxed=%s one_liner=%s",
                symbol,
                strength,
                alpha_data.get("relaxed_parameter", "none"),
                str(alpha_data.get("one_liner", ""))[:80],
            )
            return alpha_data

        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Alpha review failed for %s — original decision unaffected",
                symbol,
                exc_info=True,
            )
            return None
        finally:
            self._record_trace(
                cosmos,
                agent_type=agent_type,
                symbol=symbol,
                system_prompt=instructions,
                user_message=message,
                response_text=response_text,
                model=resolved_model,
                parsed=alpha_data if isinstance(alpha_data, dict) else None,
                phase="alpha",
                duration_seconds=round(time.time() - start, 2),
                error=error,
                run_id=run_id,
                parent_trace_id=parent_trace_id,
            )

    def _build_market_data_block(self, data: dict, symbol: str, exchange: str,
                                options_chain_text: str = None) -> str:
        """Build the market data text block for supervisor/alpha context.

        Parameters
        ----------
        options_chain_text : str, optional
            Pre-filtered options chain text to include. When provided, the alpha
            agent can reference specific strikes/premiums for alternatives.
        """
        block = f"""--- OVERVIEW PAGE ({exchange}:{symbol}) ---
{data.get('overview', '')}

--- TECHNICALS PAGE ({exchange}:{symbol}) ---
{data.get('technicals', '')}

--- FORECAST PAGE ({exchange}:{symbol}) ---
{data.get('forecast', '')}

--- DIVIDENDS PAGE ({exchange}:{symbol}) ---
{data.get('dividends', '')}"""
        if options_chain_text:
            block += f"""

--- OPTIONS CHAIN (filtered subset for alternatives) ---
{options_chain_text}"""
        return block

    def _build_alpha_options_chain(
        self,
        data: dict,
        agent_type: str,
        current_strike: float = None,
        current_expiration: str = None,
    ) -> str:
        """Build a filtered options chain text for the alpha agent.

        For CC/open_call: calls only, delta-filtered.
        For CSP/open_put: puts only, delta-filtered.
        For buy_tracker: returns empty string (no options).

        For open position monitoring, excludes the EXACT currently-held contract
        (same strike AND expiration) to prevent no-op roll suggestions, BUT
        surfaces the current contract's buyback cost as a labeled reference.
        """
        if agent_type == "buy_tracker":
            return ""
        raw_chain = data.get('options_chain', '')
        if not raw_chain:
            return ""
        try:
            structured = json.loads(raw_chain) if isinstance(raw_chain, str) else raw_chain
        except (json.JSONDecodeError, TypeError):
            return ""
        if not structured.get("calls") and not structured.get("puts"):
            return ""
        # Determine option type (monitor variants map to their base type)
        if agent_type in ("covered_call", "open_call", "open_call_monitor"):
            option_type = "call"
        elif agent_type in ("cash_secured_put", "open_put", "open_put_monitor"):
            option_type = "put"
        else:
            return ""
        # Agent-prompt seam (Danny's zero-free decision §2.2/§4): normalize
        # through the frozen `to_agent_view` boundary *before* any filter
        # runs (mirrors `_format_options_chain`/`_format_current_contract_chain`
        # above), so both the candidate chain serialized below via
        # `json.dumps(structured)` and `current_contract` (captured from
        # this same normalized `structured`) already carry nulled
        # quote/Greek fields instead of raw provider zeros.
        # `filter_options_chain_by_delta` already requires `delta is not
        # None`, so a nulled Greek is safely excluded with no special-
        # casing needed here.
        from src.options_chain_cache import apply_agent_view
        structured = apply_agent_view(structured)
        structured = filter_options_chain_by_type(structured, option_type)
        # Capture current contract BEFORE delta filter (for buyback cost reference)
        current_contract = None
        if current_strike is not None and current_expiration is not None:
            current_contract = get_contract(structured, current_strike, current_expiration, option_type)
        # Apply delta filter to candidate chain
        structured = filter_options_chain_by_delta(structured)
        # Exclude the EXACT current contract (same strike AND expiration)
        if current_strike is not None and current_expiration is not None:
            structured = exclude_contract(structured, current_strike, current_expiration, option_type)
        # Build the response text
        candidates_exist = bool(structured.get("calls") or structured.get("puts"))
        # If no candidates AND no current_contract, return empty
        if not candidates_exist and current_contract is None:
            return ""
        result_parts = []
        if candidates_exist:
            result_parts.append(OPTIONS_CHAIN_SCHEMA_DESCRIPTION + "\n" + json.dumps(structured, indent=2))
        # Append CURRENT POSITION reference block if available
        if current_contract is not None:
            buyback_cost = executable_buyback_ask(current_contract.get("ask"))
            buyback_available = buyback_cost is not None
            ref_block = {
                "strike": float(current_strike),
                "expiration": current_expiration,
                "bid": current_contract.get("bid"),
                "ask": buyback_cost,
                "buyback_cost": buyback_cost,
                "buyback_available": buyback_available,
                "incomplete_data": not buyback_available,
                "delta": current_contract.get("delta"),
                "last": current_contract.get("last"),
            }
            ref_text = (
                "\n\n=== CURRENT POSITION (buyback-cost reference — NOT a roll candidate) ===\n"
                + json.dumps(ref_block, indent=2)
                + "\n\nNote: buyback_cost is the positive finite ask (cost to buy-to-close the current short contract). "
                + "If it is null, buyback/P&L/CLOSE economics are N/A; bid, last, mark, and mid cannot confirm CLOSE. "
                + "Use it to compare closing vs rolling. Do NOT propose this exact strike+expiration as a roll/re-sell target."
            )
            result_parts.append(ref_text)
        return "".join(result_parts)

    async def run_symbol_agent(
        self,
        name: str,
        instructions: str,
        symbol: str,
        exchange: str,
        agent_type: str,
        cosmos: CosmosDBService,
        context_provider: ContextProvider,
        max_activity_entries: int = 2,
        fetcher=None,
        model: str = None,
        supervisor_model: str = None,
        alpha_model: str = None,
        symbol_category: str = None,
        run_trigger: str = "scheduled",
        force_alpha: bool = False,
    ):
        """Run agent analysis for a single symbol.

        Args:
            name: Agent name (e.g. "CoveredCallAgent")
            instructions: Base instructions for the agent
            symbol: Ticker symbol (e.g. "AAPL")
            exchange: Exchange code (e.g. "NASDAQ")
            agent_type: Agent type key (e.g. "covered_call")
            cosmos: CosmosDBService instance for persistence
            context_provider: ContextProvider for activity history injection
            max_activity_entries: Max recent activities for context (0–5)
            fetcher: YFinanceDataProvider instance (shared across symbols)
            run_trigger: Execution provenance — "scheduled" (cron) or
                "manual" (dashboard/API triggered). Purely descriptive;
                does not affect gating on its own.
            force_alpha: When True, requests an Alpha Advisor review even
                when neither an alert nor a due prolonged-WAIT review would
                otherwise trigger one. Never overrides the buy_tracker
                skip. Defaults to False, which reproduces today's behavior
                exactly for every existing (scheduled) caller.
        """
        print(f"\n--- Analyzing {symbol} ---")
        logger.info("Starting pre-fetch + agent.run() for symbol=%s", symbol)

        analysis_ts = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)
        run_start = time.time()
        # Correlates every trace written during this one decision cycle
        # (analysis phase plus any supervisor/alpha reviews it spawns) --
        # minted before the try: block so it's available even if the
        # cycle fails before producing an activity (Supervisor/Alpha
        # tracing design, 2026-08-29).
        run_id = str(uuid4())

        try:
            # Context injection from CosmosDB
            previous_context = context_provider.get_context(
                symbol, agent_type, max_entries=max_activity_entries,
            )

            # Pre-fetch all market data via yfinance
            data = await fetcher.fetch_all(symbol, force_refresh=True)

            # Pre-computed enrichment (all agent types) + IV/HV volatility
            # context (options sell/monitor agents only — buy_tracker ignores
            # options by design).
            _enrichment_block = self._build_enrichment_block(symbol, cosmos)
            _is_options_agent = agent_type != "buy_tracker"
            _next_earnings = cosmos.get_next_earnings_date(symbol) if _is_options_agent else None
            _volatility_block = (
                self._volatility_text(data, _next_earnings) if _is_options_agent else ""
            )
            _enrichment_section = f"\n--- ENRICHMENT ({symbol}) ---\n{_enrichment_block}\n" if _enrichment_block else ""
            _volatility_section = f"\n--- VOLATILITY ({symbol}) ---\n{_volatility_block}\n" if _volatility_block else ""

            _is_buy_tracker = agent_type == "buy_tracker"
            _is_following_sell = agent_type in ("covered_call", "cash_secured_put")
            _technical_evidence = None
            if _is_following_sell:
                try:
                    raw_evidence = data.get("sell_technical_evidence")
                    _technical_evidence = json.loads(raw_evidence) if isinstance(raw_evidence, str) else raw_evidence
                    if not isinstance(_technical_evidence, dict):
                        _technical_evidence = None
                except (TypeError, ValueError):
                    _technical_evidence = None
            _technical_section = (
                "\n--- TECHNICAL EVIDENCE (daily bars) ---\n"
                + json.dumps(_technical_evidence, allow_nan=False)
                + "\n"
                if _technical_evidence is not None
                else "\n--- TECHNICAL EVIDENCE ---\nUnavailable; do not infer missing values.\n"
                if _is_following_sell else ""
            )
            if _is_buy_tracker:
                # Buy Tracker is a stock-accumulation agent: it must NOT receive
                # any options-selling context (category/delta/premium/IV rules,
                # options chain, volatility). Keep only stock technicals + enrichment.
                message = f"""Analyze {symbol} (exchange: {exchange}) for BUY-only accumulation timing.

=== PRE-FETCHED MARKET DATA ===

--- OVERVIEW ({symbol}) ---
{data['overview']}

--- TECHNICALS ({symbol}) ---
{data['technicals']}

--- FORECAST ({symbol}) ---
{data['forecast']}

--- DIVIDENDS ({symbol}) ---
{data['dividends']}
{_enrichment_section}
=== END OF DATA ===

Previous activities for {symbol}:
{previous_context}

Current UTC timestamp: {analysis_ts}
All market data has been pre-fetched above. Do NOT use any browser tools — analyze the data provided and output your activity in the required JSON format. Use the timestamp above in your JSON output; do NOT generate your own."""
            else:
                message = f"""Analyze {symbol} (exchange: {exchange}).
Category: {(symbol_category or "Balanced").replace("_", " ").title()}
→ Load the **category-params** skill for category-specific thresholds. All base rules (earnings gate, DTE ≤ 45, etc.) still apply — the category skill ONLY adjusts delta ranges, premium minimums, and IV requirements.

=== PRE-FETCHED MARKET DATA ===

--- OVERVIEW ({symbol}) ---
{data['overview']}

--- TECHNICALS ({symbol}) ---
{data['technicals']}
{_technical_section}

--- FORECAST ({symbol}) ---
{data['forecast']}

--- DIVIDENDS ({symbol}) ---
{data['dividends']}
{_enrichment_section}{_volatility_section}
--- OPTIONS CHAIN ({symbol}) ---
{self._format_options_chain(data.get('options_chain', ''), symbol)}

=== END OF DATA ===

Previous activities for {symbol}:
{previous_context}

Current UTC timestamp: {analysis_ts}
All market data has been pre-fetched above. Do NOT use any browser tools — analyze the data provided and output your activity in the required JSON format. Use the timestamp above in your JSON output; do NOT generate your own."""

            # Resolve category-specific skill based on agent type and symbol category
            _category_skill = self._resolve_category_skill(agent_type, symbol_category)
            if _is_buy_tracker:
                # Buy Tracker instructions are self-contained; sell/monitor skills
                # (earnings-gate-sell, risk-flags, category params) would inject
                # options-selling concepts, so load none.
                _skill_names = []
            else:
                _skill_names = ["earnings-gate-sell", "data-source", "risk-flags"]
                if _category_skill:
                    _skill_names.append(_category_skill)
            _skills = self._get_skills_provider(_skill_names)
            function_id = "buy_tracker" if agent_type == "buy_tracker" else "analysis"
            agent = Agent(
                client=self._get_client(model, function_id),
                name=name,
                instructions=instructions,
                context_providers=[_skills] if _skills else None,
            )
            result = await agent.run(message)
            response_text = result.text or str(result)

            logger.info(
                "agent.run() completed for %s – response length=%d",
                symbol, len(response_text),
            )
            logger.debug(
                "Response first 500 chars for %s: %s",
                symbol, response_text[:500],
            )

            print(f"Response: {response_text[:200]}...")

            # Parse activity from agent output
            activity_line, json_data = self._extract_activity_line(symbol, response_text)

            # Validate premium against actual chain data
            if json_data is not None:
                json_data = self._validate_premium_against_chain(
                    json_data, data.get('options_chain', ''), symbol, agent_type,
                )

            # Build activity payload
            activity_payload: Dict = {}
            if json_data is not None:
                activity_payload = dict(json_data)
                activity_payload["timestamp"] = analysis_ts
            else:
                activity_payload = {
                    "symbol": symbol,
                    "exchange": exchange,
                    "summary": activity_line,
                    "timestamp": analysis_ts,
                }
            if _is_following_sell:
                activity_payload["technical_evidence"] = _technical_evidence
                if not isinstance(activity_payload.get("technical_analysis"), str):
                    activity_payload.pop("technical_analysis", None)

            # Buy Tracker has one canonical post-LLM decision. Normalize it
            # before alerting, evaluation, persistence, tracing, or notification.
            buy_tracker_evidence = None
            if _is_buy_tracker:
                buy_tracker_evidence = build_buy_tracker_evidence(data)
                activity_payload = normalize_buy_tracker_activity(
                    activity_payload, buy_tracker_evidence,
                )
                price = activity_payload.get("underlying_price")
                price_text = (
                    f"${float(price):.2f}"
                    if (
                        isinstance(price, (int, float))
                        and not isinstance(price, bool)
                        and math.isfinite(float(price))
                    )
                    else "N/A"
                )
                reason_short = str(activity_payload.get("reason") or "")[:120]
                entry_zone = activity_payload.get("entry_zone")
                entry_text = (
                    str(entry_zone).strip()
                    if str(entry_zone or "").strip()
                    else "N/A"
                )
                activity_payload["summary"] = (
                    f"SUMMARY: {symbol} | {activity_payload['activity']} buy tracker | "
                    f"Price {price_text} | Score {activity_payload['score']} | "
                    f"Entry {entry_text} | {reason_short}"
                )

            # Determine if this is an alert (anything NOT wait/hold/do_nothing)
            is_alert = self._is_alert(response_text, activity_payload)
            activity_payload["is_alert"] = is_alert

            # If alert, merge alert-enrichment fields into activity payload
            if is_alert:
                alert_enrichment = self._extract_alert_enrichment(activity_payload)
                activity_payload.update(alert_enrichment)

            # ── Structured rule evaluation (deterministic, post-corrections) ──
            # No silent degradation: evaluator errors must propagate to the
            # outer handler so no activity is ever persisted successfully
            # without a rule_evaluation (unconditional persistence contract).
            activity_payload["rule_evaluation"] = build_rule_evaluation(
                agent_type,
                activity_payload,
                category=symbol_category,
                enrichment_data=buy_tracker_evidence,
                volatility=self._volatility_summary(data),
                next_earnings_date=_next_earnings,
            )

            # Join key for the trace layer (Supervisor/Alpha tracing
            # design §5) -- lets a reader navigate from a failed/forced
            # `alpha_run` on this activity to every model call behind it.
            activity_payload["run_id"] = run_id

            # Write activity to CosmosDB (unified write path)
            dec_doc = cosmos.write_activity(
                symbol=symbol,
                agent_type=agent_type,
                activity_data=activity_payload,
                timestamp=analysis_ts,
            )

            # ── Execution trace (observability, best-effort) ──────────
            analysis_trace_id = self._record_trace(
                cosmos,
                agent_type=agent_type,
                symbol=symbol,
                system_prompt=instructions,
                user_message=message,
                response_text=response_text,
                model=model,
                skills=_skill_names,
                parsed=activity_payload,
                is_alert=is_alert,
                phase="analysis",
                duration_seconds=round(time.time() - run_start, 2),
                run_trigger=run_trigger,
                force_alpha=force_alpha,
                run_id=run_id,
                parent_trace_id=None,
            )

            # ── Supervisor/Alpha reviews (skip for agent types without playbooks) ──
            _skip_reviews = agent_type in ("buy_tracker",)
            supervisor_view = None
            alpha_view = None
            prolonged_wait = False
            alpha_run_meta = None

            if _skip_reviews:
                # buy_tracker (and any future no-playbook agent type) never
                # runs Alpha, even when explicitly forced — highest-precedence
                # interaction rule (danny-force-alpha-design.md §6).
                if force_alpha:
                    alpha_run_meta = {
                        "trigger": run_trigger,
                        "forced": True,
                        "status": "skipped_agent_type",
                    }
            else:
                alpha_chain_text = self._build_alpha_options_chain(data, agent_type)
                market_data = self._build_market_data_block(data, symbol, exchange)
                alpha_market_data = self._build_market_data_block(data, symbol, exchange, options_chain_text=alpha_chain_text)
                if _technical_section:
                    market_data += _technical_section
                    alpha_market_data += _technical_section

                if is_alert:
                    alert_activity = activity_payload.get("activity", "ALERT")
                    print(f"⚠️ {alert_activity} ALERT logged for {symbol}")
                    # Both supervisor + alpha run in parallel
                    supervisor_view, alpha_view = await asyncio.gather(
                        self._run_supervisor_review(
                            activity_payload=activity_payload,
                            market_data=market_data,
                            previous_context=previous_context,
                            agent_type=agent_type,
                            model=supervisor_model,
                            cosmos=cosmos,
                            run_id=run_id,
                            parent_trace_id=analysis_trace_id,
                        ),
                        self._run_alpha_review(
                            activity_payload=activity_payload,
                            market_data=alpha_market_data,
                            previous_context=previous_context,
                            agent_type=agent_type,
                            model=alpha_model,
                            cosmos=cosmos,
                            run_id=run_id,
                            parent_trace_id=analysis_trace_id,
                        ),
                    )
                    # An alert always runs Alpha on its own merits — never
                    # "forced" for provenance purposes, and therefore a due
                    # review that legitimately resets the cooldown.
                    alpha_run_meta = {
                        "trigger": run_trigger,
                        "forced": False,
                        "status": "ok" if alpha_view is not None else "failed",
                    }
                else:
                    prolonged_wait = self._detect_prolonged_wait(cosmos, symbol, agent_type)
                    run_alpha = prolonged_wait or force_alpha
                    if run_alpha:
                        print(f"⏳ Prolonged WAIT detected for {symbol} — triggering supervisor + alpha review")
                        # Both supervisor + alpha run in parallel
                        supervisor_view, alpha_view = await asyncio.gather(
                            self._run_supervisor_review(
                                activity_payload=activity_payload,
                                market_data=market_data,
                                previous_context=previous_context,
                                agent_type=agent_type,
                                model=supervisor_model,
                                cosmos=cosmos,
                                run_id=run_id,
                                parent_trace_id=analysis_trace_id,
                            ),
                            self._run_alpha_review(
                                activity_payload=activity_payload,
                                market_data=alpha_market_data,
                                previous_context=previous_context,
                                agent_type=agent_type,
                                model=alpha_model,
                                cosmos=cosmos,
                                run_id=run_id,
                                parent_trace_id=analysis_trace_id,
                            ),
                        )
                        # Only forced when it ran *purely* because of
                        # force_alpha — a due prolonged-WAIT review is not
                        # "forced" even if force_alpha also happened to be
                        # True on this call, and it correctly resets the
                        # cooldown (H1 mitigation).
                        forced = force_alpha and not prolonged_wait
                        alpha_run_meta = {
                            "trigger": run_trigger,
                            "forced": forced,
                            "status": "ok" if alpha_view is not None else "failed",
                        }
                    else:
                        # Supervisor runs alone (unconditional)
                        supervisor_view = await self._run_supervisor_review(
                            activity_payload=activity_payload,
                            market_data=market_data,
                            previous_context=previous_context,
                            agent_type=agent_type,
                            model=supervisor_model,
                            cosmos=cosmos,
                            run_id=run_id,
                            parent_trace_id=analysis_trace_id,
                        )
                        alpha_view = None
                        print(f"Logged activity")

            # Persist supervisor result (always)
            if supervisor_view is not None:
                cosmos.update_activity_field(
                    doc_id=dec_doc["id"],
                    symbol=symbol,
                    field="supervisor_view",
                    value=supervisor_view,
                )
                print(f"🛡️ Supervisor [{supervisor_view['challenge_strength']}]: {supervisor_view['one_liner']}")

            # Persist alpha result (conditional)
            if alpha_view is not None:
                cosmos.update_activity_field(
                    doc_id=dec_doc["id"],
                    symbol=symbol,
                    field="alpha_view",
                    value=alpha_view,
                )
                print(f"🔍 Alpha [{alpha_view['opportunity_strength']}]: {alpha_view['one_liner']}")

            # Persist execution-mode provenance for Alpha (trigger/forced/
            # status) whenever Alpha was attempted or deliberately skipped
            # under forcing — even on failure — so downstream cooldown
            # detection and observability never depend on alpha_view alone
            # (danny-force-alpha-design.md §8).
            if alpha_run_meta is not None:
                cosmos.update_activity_field(
                    doc_id=dec_doc["id"],
                    symbol=symbol,
                    field="alpha_run",
                    value=alpha_run_meta,
                )

            # Telegram notifications
            if is_alert and self.telegram_notifier:
                alert_data = {
                    "timestamp": analysis_ts,
                    "symbol": symbol,
                    "exchange": exchange,
                    "activity": activity_payload.get("activity", "SELL"),
                    "strike": activity_payload.get("strike"),
                    "expiration": activity_payload.get("expiration"),
                    "underlying_price": activity_payload.get("underlying_price"),
                    "confidence": activity_payload.get("confidence"),
                    "risk_rating": activity_payload.get("risk_rating"),
                    "risk_flags": activity_payload.get("risk_flags"),
                    "premium": activity_payload.get("premium"),
                }
                if supervisor_view is not None:
                    alert_data["supervisor_view"] = supervisor_view
                if alpha_view is not None:
                    alert_data["alpha_view"] = alpha_view
                self.telegram_notifier.send_alert(
                    symbol=symbol, agent_type=agent_type,
                    alert_data=alert_data, is_roll=False,
                )
            elif prolonged_wait and self.telegram_notifier:
                has_supervisor_finding = (supervisor_view is not None and
                                          supervisor_view.get("challenge_strength") in ("MODERATE", "STRONG"))
                has_alpha_finding = (alpha_view is not None and
                                    alpha_view.get("opportunity_strength") in ("MODERATE", "STRONG"))
                if has_supervisor_finding or has_alpha_finding:
                    self.telegram_notifier.send_prolonged_wait_alert(
                        symbol=symbol,
                        agent_type=agent_type,
                        supervisor_view=supervisor_view,
                        alpha_view=alpha_view,
                        consecutive_waits=self.PROLONGED_WAIT_THRESHOLD,
                        underlying_price=activity_payload.get("underlying_price"),
                    )

        except Exception as e:
            logger.error(
                "agent.run() FAILED for %s:\n%s",
                symbol, traceback.format_exc(),
            )
            print(f"Error analyzing {symbol}: {e}")
            cosmos.write_activity(
                symbol=symbol,
                agent_type=agent_type,
                activity_data={
                    "error": str(e),
                    "symbol": symbol,
                    "exchange": exchange,
                    "timestamp": analysis_ts,
                    "is_alert": False,
                    "run_id": run_id,
                },
                timestamp=analysis_ts,
            )

        # ── Telemetry (best-effort, never blocks) ─────────────────
        try:
            total_duration = round(time.time() - run_start, 2)
            cosmos.write_telemetry("agent_run", {
                "symbol": symbol,
                "agent_type": agent_type,
                "duration_seconds": total_duration,
            })
        except Exception:
            logger.debug("Telemetry write skipped for %s", symbol)

    # ------------------------------------------------------------------
    # Position Monitor (single position, CosmosDB-backed)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Phase 1 → Phase 2 handoff detection
    # ------------------------------------------------------------------

    @staticmethod
    def _try_extract_handoff_json(response_text: str) -> Optional[Dict]:
        """Extract a handoff JSON block from Phase 1 output.

        A handoff block contains ``action_needed`` (a ROLL_* action)
        signalling that Phase 2 (roll management) should run.  Returns *None*
        when the output is a WAIT activity, the action is invalid, or cannot
        be parsed.

        Invalid actions (bare ``ROLL`` or unknown values) are rejected here
        with a warning so Phase 2 never runs with an ambiguous direction.
        """

        def _validate_action(data: Dict) -> Optional[Dict]:
            """Return *data* if action_needed is valid, else *None*."""
            action = str(data.get("action_needed", "")).upper().strip()
            if action in VALID_ROLL_ACTIONS:
                return data
            if action == "ROLL":
                logger.warning(
                    "Phase 1 returned bare 'ROLL' (no direction) — "
                    "rejecting handoff (will treat as WAIT)",
                )
            else:
                logger.warning(
                    "Phase 1 returned invalid action_needed '%s' — "
                    "rejecting handoff (will treat as WAIT)",
                    action,
                )
            return None

        # Check fenced ```json blocks first
        for block in re.findall(r'```json\s*\n(.*?)```', response_text, re.DOTALL):
            block = block.strip()
            try:
                data = json.loads(block)
                if isinstance(data, dict) and "action_needed" in data:
                    return _validate_action(data)
            except json.JSONDecodeError:
                continue

        # Fallback: raw JSON object containing "action_needed"
        for match in re.finditer(r'\{[^{}]*"action_needed"\s*:', response_text):
            start = match.start()
            depth = 0
            for i in range(start, len(response_text)):
                if response_text[i] == '{':
                    depth += 1
                elif response_text[i] == '}':
                    depth -= 1
                    if depth == 0:
                        candidate = response_text[start:i + 1]
                        try:
                            data = json.loads(candidate)
                            if isinstance(data, dict) and "action_needed" in data:
                                return _validate_action(data)
                        except json.JSONDecodeError:
                            break
        return None

    # ------------------------------------------------------------------
    # Phase 1: Position Assessment
    # ------------------------------------------------------------------

    async def _run_position_assessment(
        self,
        name: str,
        instructions: str,
        symbol: str,
        exchange: str,
        position_type: str,
        strike: float,
        expiration: str,
        data: dict,
        previous_context: str,
        analysis_ts: str,
        current_contract_chain: str = "",
        model: str = None,
        health_metrics: str = "",
        extra_context: str = "",
        position_identity: dict | None = None,
        cosmos=None,
        agent_type: str = None,
        run_trigger: str = "scheduled",
        force_alpha: bool = False,
        run_id: str = None,
    ) -> Tuple[str, Optional[Dict], Optional[Dict], Optional[str]]:
        """Run Phase 1 — position assessment agent.

        Returns:
            (response_text, activity_json, handoff_json, assessment_trace_id)
            - activity_json is set when agent outputs a standard activity (WAIT).
            - handoff_json is set when agent outputs an action_needed (ROLL).
            Exactly one of activity_json / handoff_json will be non-None on success.
            - assessment_trace_id is this phase's own trace document id (or
              None if tracing was disabled/failed) -- the pipeline entry
              point for the monitor path, so its parent_trace_id is always
              None.
        """
        health_section = ""
        if health_metrics:
            health_section = f"""
--- POSITION HEALTH METRICS (supplementary) ---
{health_metrics}

"""
        _, technical_section = _monitor_technical_evidence(data)
        instructions = (instructions or "") + MONITOR_TECHNICAL_EVIDENCE_INSTRUCTIONS
        message = f"""Analyze open {position_type} position for {symbol}:
- Current strike: ${strike}
- Current expiration: {expiration}
- Exchange: {exchange}

=== AUTHORITATIVE POSITION IDENTITY ===
{json.dumps(position_identity or {}, indent=2, default=str)}

=== PRE-FETCHED MARKET DATA ===

--- OVERVIEW ({symbol}) ---
{data['overview']}

--- TECHNICALS ({symbol}) ---
{data['technicals']}
{technical_section}

--- FORECAST ({symbol}) ---
{data['forecast']}
{extra_context}
--- CURRENT CONTRACT ({position_type.upper()} ${strike} exp {expiration}) ---
{current_contract_chain}
{health_section}=== END OF DATA ===

Previous monitor activities for {symbol}:
{previous_context}

Current UTC timestamp: {analysis_ts}
Analyze the position risk and output your response in the required JSON format. Use the timestamp above in your JSON output; do NOT generate your own."""

        _skills = self._get_skills_provider(["earnings-gate-monitor", "data-source", "activity-log", "risk-flags"])
        agent = Agent(
            client=self._get_client(model, "monitor_assessment"),
            name=name,
            instructions=instructions,
            context_providers=[_skills] if _skills else None,
        )
        _phase1_start = time.time()
        result = await agent.run(message)
        response_text = result.text or str(result)

        assessment_trace_id = self._record_trace(
            cosmos,
            agent_type=agent_type or f"open_{position_type}_monitor",
            symbol=symbol,
            system_prompt=instructions,
            user_message=message,
            response_text=response_text,
            model=model,
            skills=["earnings-gate-monitor", "data-source", "activity-log", "risk-flags"],
            phase="assessment",
            duration_seconds=round(time.time() - _phase1_start, 2),
            run_trigger=run_trigger,
            force_alpha=force_alpha,
            run_id=run_id,
            parent_trace_id=None,
        )

        logger.info(
            "Phase 1 (assessment) completed for %s – response length=%d",
            symbol, len(response_text),
        )
        logger.debug(
            "Phase 1 first 500 chars for %s: %s",
            symbol, response_text[:500],
        )
        print(f"Phase 1 response: {response_text[:200]}...")

        # Try handoff first (action_needed), then standard activity
        handoff_json = self._try_extract_handoff_json(response_text)
        if handoff_json is not None:
            return response_text, None, handoff_json, assessment_trace_id

        # Standard activity (WAIT path)
        activity_json = self._try_extract_json(response_text)
        return response_text, activity_json, None, assessment_trace_id

    # ------------------------------------------------------------------
    # Phase 2: Roll Management
    # ------------------------------------------------------------------

    async def _run_roll_management(
        self,
        name: str,
        roll_instructions: str,
        handoff_json: Dict,
        filtered_chain_text: str,
        analysis_ts: str,
        full_symbol: str,
        model: str = None,
        category_delta_context: str = "",
        cosmos=None,
        agent_type: str = None,
        run_trigger: str = "scheduled",
        force_alpha: bool = False,
        run_id: str = None,
        parent_trace_id: str = None,
    ) -> Tuple[str, Optional[Dict], Optional[str]]:
        """Run Phase 2 — roll management agent.

        Receives the Phase 1 handoff payload and the full filtered options
        chain.  Returns (response_text, json_data, roll_trace_id) --
        response_text/json_data following the same activity schema as the
        original single-agent output; roll_trace_id is this phase's own
        trace document id (or None), with parent_trace_id pointing back at
        the assessment phase that preceded it.
        """
        phase1_text = json.dumps(handoff_json, indent=2)
        roll_instructions = (roll_instructions or "") + MONITOR_TECHNICAL_EVIDENCE_INSTRUCTIONS

        message = f"""POSITION ASSESSMENT RESULT:
{phase1_text}
{category_delta_context}
ROLL CANDIDATES:
{filtered_chain_text}

Based on the assessment and candidates above, select the best roll candidate and produce the final activity JSON.
Pick a candidate by its row number. Use the pre-computed values (net credit, DTE, etc.) directly — do NOT recalculate.

Current UTC timestamp: {analysis_ts}
Output your activity in the required JSON format. Use the timestamp above in your JSON output; do NOT generate your own."""

        _skills = self._get_skills_provider(["roll-economics", "risk-flags"])
        agent = Agent(
            client=self._get_client(model, "monitor_roll"),
            name=f"{name}_roll",
            instructions=roll_instructions,
            context_providers=[_skills] if _skills else None,
        )
        _phase2_start = time.time()
        result = await agent.run(message)
        response_text = result.text or str(result)

        json_data = self._try_extract_json(response_text)
        roll_trace_id = self._record_trace(
            cosmos,
            agent_type=agent_type or "position_monitor",
            symbol=full_symbol,
            system_prompt=roll_instructions,
            user_message=message,
            response_text=response_text,
            model=model,
            skills=["roll-economics", "risk-flags"],
            parsed=json_data,
            phase="roll",
            duration_seconds=round(time.time() - _phase2_start, 2),
            run_trigger=run_trigger,
            force_alpha=force_alpha,
            run_id=run_id,
            parent_trace_id=parent_trace_id,
        )

        logger.info(
            "Phase 2 (roll mgmt) completed for %s – response length=%d",
            full_symbol, len(response_text),
        )
        logger.debug(
            "Phase 2 first 500 chars for %s: %s",
            full_symbol, response_text[:500],
        )
        print(f"Phase 2 response: {response_text[:200]}...")

        return response_text, json_data, roll_trace_id

    @staticmethod
    def _build_position_snapshot_data(
        data: dict,
        strike: float,
        position_type: str,
        timestamp: str,
        expiration: str = "",
        premium_received: Optional[float] = None,
    ) -> Optional[Dict]:
        """Extract the point-in-time metrics persisted for open positions."""
        def _parse_payload(raw_value) -> dict:
            if isinstance(raw_value, dict):
                return raw_value
            if isinstance(raw_value, str):
                try:
                    return json.loads(raw_value)
                except (json.JSONDecodeError, TypeError):
                    return {}
            return {}

        def _to_float(value) -> Optional[float]:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        overview = _parse_payload(data.get("overview"))
        technicals = _parse_payload(data.get("technicals"))
        fundamentals = overview.get("fundamentals") or {}
        current_price_field = fundamentals.get("current_price") or {}
        current_price = current_price_field.get("value") if isinstance(current_price_field, dict) else current_price_field
        current_price = _to_float(current_price)
        if current_price is None:
            current_price = _to_float(technicals.get("price"))
        strike_value = _to_float(strike)
        if current_price is None or strike_value is None:
            return None

        indicators = ((technicals.get("oscillators") or {}).get("indicators") or {})
        rsi_14 = _to_float((indicators.get("RSI") or {}).get("value"))
        macd_level = _to_float((indicators.get("MACD.macd") or {}).get("value"))
        adx = _to_float((indicators.get("ADX") or {}).get("value"))
        gap_absolute = (
            current_price - strike_value
            if position_type == "call"
            else strike_value - current_price
        )
        gap_percent = (gap_absolute / strike_value * 100.0) if strike_value else None

        midprice = None
        buyback_ask = None
        pnl_pct = None
        if expiration:
            from src.dps_scorer import extract_greeks_from_chain
            chain_json = data.get("options_chain", "{}")
            greeks = extract_greeks_from_chain(chain_json, strike_value, expiration, position_type)
            if greeks:
                buyback_ask = executable_buyback_ask(greeks.get("ask"))
            if greeks and greeks.get("mid") is not None:
                midprice = _to_float(greeks["mid"])
            elif greeks:
                bid = _to_float(greeks.get("bid"))
                ask = _to_float(greeks.get("ask"))
                midprice = robust_mid_optional(bid, ask)

        pnl_mark = midprice
        if pnl_mark is not None and premium_received is not None and premium_received > 0:
            pnl_pct = round((premium_received - pnl_mark) / premium_received * 100, 2)

        result = {
            "timestamp": timestamp,
            "expiration": expiration,
            "underlying_price": round(current_price, 4),
            "strike": strike_value,
            "gap_absolute": round(gap_absolute, 4),
            "gap_percent": round(gap_percent, 4) if gap_percent is not None else None,
            "rsi_14": rsi_14,
            "macd_level": macd_level,
            "adx": adx,
        }
        if midprice is not None:
            result["midprice"] = round(midprice, 4)
        if position_type == "call":
            result["buyback_ask"] = buyback_ask
            result["buyback_per_share"] = buyback_ask
            result["buyback_available"] = buyback_ask is not None
            result["incomplete_data"] = buyback_ask is None
        if premium_received is not None:
            result["premium_received"] = round(premium_received, 4)
        if pnl_pct is not None:
            result["pnl_pct"] = pnl_pct

        return result

    # ------------------------------------------------------------------
    # Position Monitor — 2-phase orchestrator
    # ------------------------------------------------------------------

    async def run_position_monitor(
        self,
        name: str,
        symbol: str,
        exchange: str,
        position: dict,
        agent_type: str,
        cosmos: CosmosDBService,
        context_provider: ContextProvider,
        max_activity_entries: int = 2,
        fetcher=None,
        assessment_instructions: str = None,
        roll_instructions: str = None,
        assessment_model: str = None,
        roll_model: str = None,
        supervisor_model: str = None,
        alpha_model: str = None,
        symbol_category: str = None,
        run_trigger: str = "scheduled",
        force_alpha: bool = False,
    ):
        """Run position monitor for a single open position (2-phase).

        * **Phase 1 (Position Assessment):** Evaluates position risk using
          overview, technicals, forecast, and previous context — no full chain.
          If the result is WAIT, persists and returns immediately.
        * **Phase 2 (Roll Management):** Only invoked when Phase 1 decides
          action ≠ WAIT.  Receives the Phase 1 handoff JSON plus the full
          filtered options chain and roll-specific instructions.

        Args:
            name: Agent name (e.g. "OpenCallMonitor")
            symbol: Ticker symbol
            exchange: Exchange code
            position: Position dict with strike, expiration, position_id, type
            agent_type: Agent type key (e.g. "open_call_monitor")
            cosmos: CosmosDBService instance
            context_provider: ContextProvider for history injection
            max_activity_entries: Max recent activities for context (0–5)
            fetcher: YFinanceDataProvider instance (shared)
            assessment_instructions: Phase 1 system instructions
            roll_instructions: Phase 2 system instructions
            run_trigger: Execution provenance — "scheduled" (cron) or
                "manual" (dashboard/API triggered). Purely descriptive.
            force_alpha: When True, requests an Alpha Advisor review even
                when neither an alert/roll nor a due prolonged-WAIT review
                would otherwise trigger one. Never overrides the
                incomplete-quote-wait skip. Defaults to False, which
                reproduces today's behavior exactly for every existing
                (scheduled) caller.
        """
        strike = position["strike"]
        expiration = position["expiration"]
        position_id = position.get("position_id", "")
        position_type = position.get("type", "call")
        if not str(position_id).strip():
            raise ValueError(
                f"Active {position_type} position for {symbol} has no position_id"
            )
        from .position_monitor_selection import position_identity
        authoritative_identity = position_identity(position)

        print(f"\n--- Monitoring {symbol} ${strike} exp {expiration} (2-phase) ---")
        logger.info(
            "Position monitor 2-phase for %s strike=%s exp=%s",
            symbol, strike, expiration,
        )

        analysis_ts = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)
        run_start = time.time()
        # Correlates every trace written during this one decision cycle
        # (assessment, optional roll, plus any supervisor/alpha reviews)
        # -- minted before the try: block, same rationale as
        # run_symbol_agent (Supervisor/Alpha tracing design, 2026-08-29).
        run_id = str(uuid4())

        try:
            # Context injection from CosmosDB (filtered by position)
            previous_context = context_provider.get_context(
                symbol, agent_type, max_entries=max_activity_entries,
                position_id=position_id,
                position=position,
            )

            data = await fetcher.fetch_all(symbol, force_refresh=True)
            technical_evidence, _ = _monitor_technical_evidence(data)
            # Extract premium_received from position source
            _source = position.get("source") or {}
            _premium_received = None
            try:
                _premium_received = float(_source.get("premium") or _source.get("new_premium") or 0) or None
            except (TypeError, ValueError):
                pass
            snapshot_data = self._build_position_snapshot_data(
                data, float(strike), position_type, analysis_ts,
                expiration=expiration,
                premium_received=_premium_received,
            )
            if snapshot_data is not None and position_id:
                cosmos.write_position_snapshot(symbol, position_id, snapshot_data)

            # Pre-compute the structured filtered chain (for Phase 2)
            try:
                structured_chain = json.loads(data.get('options_chain', '{}'))
            except (json.JSONDecodeError, TypeError):
                structured_chain = {"calls": {}, "puts": {}}
            dual_roll_source_available = roll_source_available(structured_chain)
            # Agent-prompt seam (Danny's zero-free decision §2.2/§4):
            # normalize before extracting the current contract or building
            # the Phase 2 filtered chain / roll candidate table below — all
            # downstream consumers of `structured_chain` see the same
            # already-nulled representation an agent's prompt does.
            from src.options_chain_cache import apply_agent_view
            structured_chain = apply_agent_view(structured_chain)
            # Retain normalized source evidence to distinguish absent quotes from
            # contracts intentionally excluded by the unchanged candidate filters.
            dual_roll_source_chain = structured_chain
            current_contract = get_contract(
                structured_chain,
                float(strike),
                expiration,
                position_type,
            )
            current_buyback_ask = executable_buyback_ask(
                current_contract.get("ask") if current_contract else None
            )
            # Keep the pre-filter held quote for deterministic roll economics.
            buyback_reference = current_contract
            open_call_quote_incomplete = (
                position_type == "call" and current_buyback_ask is None
            )
            if structured_chain.get("calls") or structured_chain.get("puts"):
                structured_chain = filter_options_chain_by_type(structured_chain, position_type)
                structured_chain = filter_options_chain_for_position(
                    structured_chain, float(strike), position_type,
                )
                structured_chain = filter_options_chain_by_delta(structured_chain)
            filtered_chain_text = (
                OPTIONS_CHAIN_SCHEMA_DESCRIPTION + "\n"
                + json.dumps(structured_chain, indent=2)
            ) if (structured_chain.get("calls") or structured_chain.get("puts")) else data.get('options_chain', '')

            # ── Two-phase execution ─────────────────────────────────
            # Phase 1 gets only the current contract's chain data
            current_contract_chain = self._format_current_contract_chain(
                data.get('options_chain', ''), symbol,
                current_strike=float(strike),
                expiration=expiration,
                option_type=position_type,
            )

            # Build position health metrics for agent context
            _health_metrics = ""
            try:
                recent_snaps = cosmos.get_position_snapshots(symbol, position_id, limit=8)
                if recent_snaps:
                    latest_snap = recent_snaps[0]  # most recent
                    parts = []
                    # P&L
                    _snap_pnl = latest_snap.get("pnl_pct")
                    if (
                        _snap_pnl is not None
                        and latest_snap.get("buyback_available") is not False
                    ):
                        parts.append(f"P&L: {_snap_pnl:.1f}%")
                    # DPS scores
                    dps_scores = [s.get("dps_score") for s in recent_snaps if s.get("dps_score") is not None]
                    if dps_scores:
                        parts.append(f"DPS Score (latest): {dps_scores[0]}/100")
                        if len(dps_scores) >= 3:
                            trend_diff = dps_scores[0] - dps_scores[-1]
                            if trend_diff > 5:
                                parts.append("DPS Trend: improving")
                            elif trend_diff < -5:
                                parts.append("DPS Trend: worsening")
                            else:
                                parts.append("DPS Trend: flat")
                    if parts:
                        _health_metrics = " | ".join(parts)

                    # DPS cliff early-warning (backtested, informational only
                    # -- see dps_scorer.detect_dps_cliff_warning docstring).
                    # Applies identically to calls and puts: the cliff/gap%/
                    # persistence thresholds are option-type agnostic.
                    from .dps_scorer import detect_dps_cliff_warning
                    _cliff = detect_dps_cliff_warning(recent_snaps)
                    if _cliff:
                        _cliff_line = (
                            f"\n⚠️ DPS CLIFF SIGNAL: DPS dropped {_cliff['dps_before']}→{_cliff['dps_after']} "
                            f"(-{_cliff['drop']} pts) within <=1 day at {_cliff['cliff_timestamp']} while "
                            f"gap% was {_cliff['gap_percent_at_cliff']}% (within 4% of strike), and has "
                            f"stayed low (latest DPS={_cliff['dps_latest']} at {_cliff['latest_timestamp']}) "
                            "rather than bouncing back. Historically this pattern has preceded defensive "
                            "rolls by a median ~5 days when it persists, but it is still noisy "
                            "(~75-85% of firings in backtesting were not followed by a defensive roll). "
                            "This does NOT mean ROLL/CLOSE is required -- explicitly justify in `reason` "
                            "whether WAIT remains appropriate based on CURRENT gap%/delta (not DPS alone). "
                            "If you conclude WAIT is still correct, add `dps_cliff_reviewed` to risk_flags."
                        )
                        _health_metrics = (_health_metrics + _cliff_line) if _health_metrics else _cliff_line.lstrip("\n")

                    # DPS/Gap convergence signal (additive, informational --
                    # see dps_scorer.detect_dps_gap_divergence docstring).
                    # Reads the most recently *scored* snapshot's persisted
                    # fields (same live-timing caveat as the cliff signal).
                    if latest_snap.get("dps_gap_warning"):
                        _div_line = (
                            f"\n⚠️ DPS/GAP CONVERGENCE: the DPS-avg and Gap% lines (relative scale, "
                            f"same as the position chart) have crossed as of {latest_snap.get('dps_gap_cross_date')} "
                            "-- gap-implied risk has overtaken DPS-implied risk, and DPS avg is "
                            "already <= 50. "
                            f"Distance={latest_snap.get('dps_gap_distance')}, trend={latest_snap.get('dps_gap_distance_trend')} "
                            "(widening = risk compounding further, narrowing = recovering). This does NOT "
                            "mean ROLL/CLOSE is required -- explicitly justify in `reason` whether WAIT "
                            "remains appropriate based on CURRENT gap%/delta."
                        )
                        _health_metrics = (_health_metrics + _div_line) if _health_metrics else _div_line.lstrip("\n")
            except Exception:
                pass

            response_text, activity_json, handoff_json, assessment_trace_id = await self._run_position_assessment(
                name=name,
                instructions=assessment_instructions,
                symbol=symbol,
                exchange=exchange,
                position_type=position_type,
                strike=strike,
                expiration=expiration,
                data=data,
                previous_context=previous_context,
                analysis_ts=analysis_ts,
                current_contract_chain=current_contract_chain,
                model=assessment_model,
                health_metrics=_health_metrics,
                extra_context=self._build_position_context_section(symbol, cosmos, data),
                position_identity=authoritative_identity,
                cosmos=cosmos,
                agent_type=agent_type,
                run_trigger=run_trigger,
                force_alpha=force_alpha,
                run_id=run_id,
            )
            for phase_payload in (activity_json, handoff_json):
                if isinstance(phase_payload, dict):
                    phase_payload["position_id"] = position_id
                    for identity_field, identity_value in authoritative_identity.items():
                        if identity_value is not None:
                            phase_payload[identity_field] = identity_value
            assessment_analysis = (
                (handoff_json or activity_json or {}).get("technical_analysis")
            )
            if handoff_json is not None:
                # The snapshot is source-authored, not model-authored.
                handoff_json["technical_evidence"] = technical_evidence
            # Tracks the trace id of whichever phase produced the FINAL
            # activity payload this cycle, for Supervisor/Alpha's
            # parent_trace_id -- reassigned to the roll phase's trace id
            # below only if Phase 2 actually runs (Supervisor/Alpha
            # tracing design §2).
            final_phase_trace_id = assessment_trace_id

            if position_type == "call":
                if handoff_json is not None:
                    profit_only_handoff = self._is_profit_only_handoff(handoff_json)
                    handoff_json = self._apply_buyback_quote_state(
                        handoff_json, current_buyback_ask,
                    )
                    if open_call_quote_incomplete and profit_only_handoff:
                        logger.info(
                            "Skipping Phase 2 for %s: profit-only handoff has no executable buyback ask",
                            symbol,
                        )
                        activity_json = self._apply_buyback_quote_state(
                            handoff_json,
                            None,
                            force_wait=True,
                        )
                        handoff_json = None
                elif activity_json is not None:
                    activity_json = self._apply_buyback_quote_state(
                        activity_json,
                        current_buyback_ask,
                        force_wait=open_call_quote_incomplete,
                    )

            if handoff_json is not None:
                # Phase 1 says action needed → run Phase 2
                logger.info(
                    "Phase 1 triggered action '%s' for %s — launching Phase 2",
                    handoff_json.get("action_needed"), symbol,
                )
                print(f"↪ Phase 1 action: {handoff_json.get('action_needed')} — running roll management…")


                # Apply direction-aware filtering so Phase 2 only sees
                # strikes/expirations valid for the roll direction.
                roll_type = handoff_json.get("action_needed", "")
                _bb_cost = None  # buyback cost — used in error handler
                if roll_type and (structured_chain.get("calls") or structured_chain.get("puts")):
                    direction_filtered = filter_options_chain_by_roll_direction(
                        structured_chain,
                        current_strike=float(strike),
                        current_expiration=expiration,
                        roll_type=roll_type,
                        option_type=position_type,
                    )
                    # Pre-compute candidates with the executable current ask.
                    _bb_cost = current_buyback_ask

                    underlying_px = float(
                        handoff_json.get("underlying_price", 0) or 0
                    )
                    filtered_chain_text = format_roll_candidates_table(
                        chain=direction_filtered,
                        current_strike=float(strike),
                        current_expiration=expiration,
                        option_type=position_type,
                        underlying_price=underlying_px,
                        roll_type=roll_type,
                        buyback_cost=_bb_cost,
                        current_contract=current_contract,
                    )
                    filtered_chain_text += build_roll_pair_context(
                        {
                            **direction_filtered, "buyback_reference": buyback_reference,
                            "source_available": dual_roll_source_available,
                        },
                        position=position,
                        assessment=handoff_json,
                        now=datetime.fromisoformat(analysis_ts.replace("Z", "+00:00")),
                        market_data=data,
                        source_chain=dual_roll_source_chain,
                    )

                try:
                    # Build category-aware delta guidance for the roll agent
                    _cat_delta_ctx = self._get_category_delta_context(
                        position_type, symbol_category
                    ) if symbol_category else ""

                    phase2_response, phase2_json, roll_trace_id = await self._run_roll_management(
                        name=name,
                        roll_instructions=roll_instructions,
                        handoff_json=handoff_json,
                        filtered_chain_text=filtered_chain_text,
                        analysis_ts=analysis_ts,
                        full_symbol=symbol,
                        model=roll_model,
                        category_delta_context=_cat_delta_ctx,
                        cosmos=cosmos,
                        agent_type=agent_type,
                        run_trigger=run_trigger,
                        force_alpha=force_alpha,
                        run_id=run_id,
                        parent_trace_id=assessment_trace_id,
                    )
                    # Use Phase 2 output as the final result
                    response_text = phase2_response
                    json_data = phase2_json
                    # Phase 2 ran -- Supervisor/Alpha now audit ITS
                    # decision, not the assessment's (design §2).
                    final_phase_trace_id = roll_trace_id

                    # Validate Phase 2 produced usable JSON
                    if json_data is None or "activity" not in (json_data or {}):
                        logger.warning(
                            "Phase 2 returned malformed output for %s — degrading to error payload",
                            symbol,
                        )
                        print(f"⚠️ Phase 2 malformed output for {symbol} — degrading to error payload")
                        raise ValueError("Phase 2 returned no valid activity JSON")

                    # Reject bare "ROLL" from Phase 2 — direction is required
                    p2_activity = str(json_data.get("activity", "")).upper().strip()
                    if p2_activity == "ROLL":
                        logger.warning(
                            "Phase 2 returned bare 'ROLL' for %s — converting to CLOSE",
                            symbol,
                        )
                        json_data["activity"] = "CLOSE"
                        json_data["reason"] = (
                            json_data.get("reason", "")
                            + " [Auto-corrected: bare ROLL converted to CLOSE"
                            " — direction was required]"
                        )
                    elif p2_activity not in VALID_PHASE2_ACTIVITIES:
                        logger.warning(
                            "Phase 2 returned invalid activity '%s' for %s — converting to CLOSE",
                            p2_activity, symbol,
                        )
                        json_data["activity"] = "CLOSE"
                        json_data["reason"] = (
                            json_data.get("reason", "")
                            + f" [Auto-corrected: invalid activity '{p2_activity}'"
                            " converted to CLOSE]"
                        )

                    # Validate that ROLL actions include specific target strike and expiration
                    p2_activity = str(json_data.get("activity", "")).upper().strip()
                    if p2_activity in VALID_ROLL_ACTIONS:
                        new_strike = json_data.get("new_strike")
                        new_expiration = json_data.get("new_expiration")
                        if new_strike is None or new_expiration is None:
                            logger.warning(
                                "Phase 2 returned %s for %s without new_strike/new_expiration — converting to CLOSE",
                                p2_activity, symbol,
                            )
                            json_data["activity"] = "CLOSE"
                            json_data["reason"] = (
                                json_data.get("reason", "")
                                + f" [Auto-corrected: {p2_activity} had no specific target"
                                " (new_strike/new_expiration missing) — converted to CLOSE]"
                            )
                            json_data["new_strike"] = None
                            json_data["new_expiration"] = None
                            json_data["estimated_roll_cost"] = None
                            if "roll_economics" in json_data:
                                json_data["roll_economics"] = None
                        elif json_data.get("roll_economics") is None:
                            logger.warning(
                                "Phase 2 returned %s for %s without roll_economics — converting to CLOSE",
                                p2_activity, symbol,
                            )
                            json_data["activity"] = "CLOSE"
                            json_data["reason"] = (
                                json_data.get("reason", "")
                                + f" [Auto-corrected: {p2_activity} had no roll_economics — converted to CLOSE]"
                            )

                except Exception as phase2_err:
                    # Phase 2 failed — persist as CLOSE with error flag.
                    # We CANNOT emit a ROLL without targets — Phase 2 is
                    # the only agent that selects strike/expiration.
                    logger.error(
                        "Phase 2 (roll mgmt) FAILED for %s: %s\n%s",
                        symbol, phase2_err, traceback.format_exc(),
                    )
                    print(f"⚠️ Phase 2 error for {symbol}: {phase2_err} — persisting as CLOSE with error flag")

                    # Build a degraded CLOSE activity from the handoff JSON
                    _raw_reason = handoff_json.get("reason", "")
                    # Sanitize internal "Agent 2" references — the reason is user-facing
                    _raw_reason = re.sub(
                        r'\s*;?\s*Agent\s*2\s+[^.]*\.?', '', _raw_reason,
                    ).strip()
                    if not _raw_reason:
                        _raw_reason = "Roll was warranted but roll agent failed."

                    # Include buyback cost if available
                    _close_reason = _raw_reason + " [Roll agent unavailable — recommend closing position]"
                    if _bb_cost is not None:
                        _close_reason += f" Buyback cost (ask): ${_bb_cost:.2f}."

                    json_data = {
                        "symbol": handoff_json.get("symbol", symbol),
                        "exchange": handoff_json.get("exchange", exchange),
                        "activity": "CLOSE",
                        "current_strike": handoff_json.get("current_strike", strike),
                        "current_expiration": handoff_json.get("current_expiration", expiration),
                        "underlying_price": handoff_json.get("underlying_price"),
                        "assignment_risk": handoff_json.get("assignment_risk"),
                        "reason": _close_reason,
                        "confidence": handoff_json.get("confidence"),
                        "roll_economics": None,
                        "risk_flags": list(handoff_json.get("risk_flags", [])) + ["roll_agent_error"],
                        "timestamp": analysis_ts,
                    }
            else:
                # Phase 1 returned WAIT — use directly
                json_data = activity_json

            # Capture the assessment-phase source data for rule evaluation
            # (handoff_json when a roll was pursued, else the WAIT activity_json).
            _rule_eval_assessment_data = handoff_json if handoff_json is not None else activity_json
            _rule_eval_has_roll_phase = handoff_json is not None

            # ── Validate premiums against actual chain data ────────────
            if json_data is not None:
                json_data = self._validate_premium_against_chain(
                    json_data, data.get('options_chain', ''), symbol, agent_type,
                )

            # ── Final safety net: no ROLL without targets ──────────────
            if json_data is not None:
                _final_act = str(json_data.get("activity", "")).upper().strip()
                if _final_act in VALID_ROLL_ACTIONS:
                    if json_data.get("new_strike") is None or json_data.get("new_expiration") is None:
                        logger.warning(
                            "Safety net: %s for %s has no targets — converting to CLOSE",
                            _final_act, symbol,
                        )
                        json_data["activity"] = "CLOSE"
                        json_data["new_strike"] = None
                        json_data["new_expiration"] = None
                        json_data["estimated_roll_cost"] = None
                        if "roll_economics" in json_data:
                            json_data["roll_economics"] = None
                        json_data["reason"] = (
                            json_data.get("reason", "")
                            + f" [Safety net: {_final_act} had no target"
                            " strike/expiration — converted to CLOSE]"
                        )

            # ── Final executable-quote safety contract for short calls ──
            if json_data is not None and position_type == "call":
                json_data = self._apply_buyback_quote_state(
                    json_data,
                    current_buyback_ask,
                    force_wait=open_call_quote_incomplete,
                    fallback_reason=(
                        handoff_json.get("reason", "")
                        if isinstance(handoff_json, dict)
                        else ""
                    ),
                )

            # ── Persist activity (common path) ────────────────────────
            activity_line, json_data = self._extract_activity_line(symbol, response_text) if json_data is None else (
                self._extract_summary_line(response_text) or "", json_data
            )

            activity_payload: Dict = {}
            if json_data is not None:
                activity_payload = dict(json_data)
                activity_payload["timestamp"] = analysis_ts
            else:
                activity_payload = {
                    "symbol": symbol,
                    "exchange": exchange,
                    "current_strike": strike,
                    "current_expiration": expiration,
                    "summary": activity_line,
                    "timestamp": analysis_ts,
                }
            activity_payload["technical_evidence"] = technical_evidence
            if (
                not isinstance(activity_payload.get("technical_analysis"), str)
                or not activity_payload["technical_analysis"].strip()
            ):
                if isinstance(assessment_analysis, str) and assessment_analysis.strip():
                    activity_payload["technical_analysis"] = assessment_analysis
                else:
                    activity_payload.pop("technical_analysis", None)
            activity_payload["position_id"] = position_id
            for identity_field in (
                "option_type", "strike", "expiration", "account_id",
                "contract_id", "instrument_id", "is_paper", "quantity",
            ):
                identity_value = authoritative_identity.get(identity_field)
                if identity_value is not None:
                    activity_payload[identity_field] = identity_value

            # Normalize monitor-agent field names so templates/APIs
            # can use standard names (strike, expiration, activity)
            activity_payload.setdefault(
                "strike",
                activity_payload.get("new_strike")
                or activity_payload.get("current_strike"),
            )
            activity_payload.setdefault(
                "expiration",
                activity_payload.get("new_expiration")
                or activity_payload.get("current_expiration"),
            )
            if "action" in activity_payload and "activity" not in activity_payload:
                activity_payload["activity"] = activity_payload["action"]

            # Determine if this is an alert (anything NOT wait/hold/do_nothing)
            is_alert = self._is_alert(response_text, json_data)
            incomplete_quote_wait = bool(
                activity_payload.get("incomplete_data")
                and activity_payload.get("buyback_available") is False
            )
            if incomplete_quote_wait:
                is_alert = False
            activity_payload["is_alert"] = is_alert


            # If alert, merge alert-enrichment fields into activity payload
            if is_alert:
                alert_enrichment = self._extract_alert_enrichment(json_data)
                activity_payload.update(alert_enrichment)

            # Candidate identity/status is application-authored, never model-authored.
            activity_payload.pop("roll_alternatives", None)
            activity_payload.pop("roll_alternative_id", None)
            dual_chain = {
                **structured_chain, "buyback_reference": buyback_reference,
                "source_available": dual_roll_source_available,
            }
            roll_alternatives = build_roll_alternatives(
                activity_payload,
                dual_chain,
                position=position,
                assessment=_rule_eval_assessment_data or {},
                now=datetime.fromisoformat(analysis_ts.replace("Z", "+00:00")),
                market_data=data,
                source_chain=dual_roll_source_chain,
            )
            # Reporting seam only: resolve calendar evidence after all policy,
            # quote corrections and candidate selection have finished.
            diagnostic_calendar_date = None
            diagnostic_calendar_failed = False
            if position_type == "call":
                try:
                    diagnostic_calendar_date = cosmos.get_next_calendar_event_date(symbol, "ex_dividend")
                except Exception:
                    diagnostic_calendar_failed = True
                    logger.warning("Ex-dividend diagnostic calendar unavailable for %s", symbol, exc_info=True)

            def ex_dividend_evidence_for(contract_strike, contract_expiration, scope):
                if position_type != "call":
                    return None
                return build_ex_dividend_evidence(
                    data, dual_roll_source_chain,
                    strike=contract_strike, expiration=contract_expiration,
                    option_type=position_type,
                    now=datetime.fromisoformat(analysis_ts.replace("Z", "+00:00")),
                    calendar_date=diagnostic_calendar_date,
                    calendar_lookup_failed=diagnostic_calendar_failed,
                    scope=scope,
                )

            if roll_alternatives is not None:
                activity_payload["roll_alternatives"] = roll_alternatives
                activity_payload["symbol_category"] = normalize_category(symbol_category)
                for alternative_id, alternative in roll_alternatives["alternatives"].items():
                    if alternative["status"] == "available":
                        scoped_activity = {
                            **activity_payload,
                            **alternative,
                            "roll_alternative_id": alternative_id,
                            "earnings_analysis": (_rule_eval_assessment_data or {}).get("earnings_analysis"),
                        }
                        alternative["rule_evaluation"] = build_rule_evaluation(
                            agent_type, scoped_activity, phase="roll", category=symbol_category,
                        )

            # ── Structured rule evaluation (deterministic, post-corrections) ──
            # Monitor activities always persist BOTH the assessment phase and,
            # when a roll was pursued, the roll phase — via a `phases` array
            # (see A1.3 in the accepted rule-evaluation design amendment).
            # No silent degradation: evaluator errors must propagate to the
            # outer handler so no activity is ever persisted successfully
            # without a rule_evaluation (unconditional persistence contract).
            assessment_eval = build_rule_evaluation(
                agent_type,
                _rule_eval_assessment_data or {},
                phase="assessment",
                category=symbol_category,
            )
            if _rule_eval_has_roll_phase:
                roll_eval = build_rule_evaluation(
                    agent_type,
                    activity_payload,
                    phase="roll",
                    category=symbol_category,
                )
                activity_payload["rule_evaluation"] = merge_phase_evaluations(
                    assessment_eval, roll_eval,
                )
            else:
                activity_payload["rule_evaluation"] = assessment_eval

            # Join key for the trace layer (Supervisor/Alpha tracing
            # design §5) -- see run_symbol_agent for the full rationale.
            activity_payload["run_id"] = run_id

            # Keep review prompts/policy identical: diagnostics are persisted
            # for the user, not supplied to Supervisor or Alpha as new signals.
            review_activity_payload = deepcopy(activity_payload)
            if agent_type == "open_call_monitor":
                activity_payload["rule_evaluation"] = add_ex_dividend_diagnostic(
                    activity_payload["rule_evaluation"],
                    ex_dividend_evidence_for(strike, expiration, "held"), "assessment",
                )
                if _rule_eval_has_roll_phase:
                    activity_payload["rule_evaluation"] = add_ex_dividend_diagnostic(
                        activity_payload["rule_evaluation"],
                        ex_dividend_evidence_for(
                            activity_payload.get("new_strike"), activity_payload.get("new_expiration"), "proposed",
                        ), "roll",
                    )
                if roll_alternatives is not None:
                    for alternative_id, alternative in roll_alternatives["alternatives"].items():
                        if alternative["status"] == "available":
                            alternative["rule_evaluation"] = add_ex_dividend_diagnostic(
                                alternative["rule_evaluation"],
                                ex_dividend_evidence_for(
                                    alternative.get("new_strike"), alternative.get("new_expiration"), alternative_id,
                                ), "roll",
                            )

            # Write activity to CosmosDB (unified write path)
            dec_doc = cosmos.write_activity(
                symbol=symbol,
                agent_type=agent_type,
                activity_data=activity_payload,
                timestamp=analysis_ts,
            )

            if is_alert:
                print(f"⚠️ ROLL ALERT logged for {symbol} ${strike} exp {expiration}")

                # ── Supervisor always runs; Alpha only on alerts / prolonged waits ──
                alpha_chain_text = self._build_alpha_options_chain(
                    data, agent_type,
                    current_strike=float(strike),
                    current_expiration=expiration
                )
                alpha_market_data = self._build_market_data_block(data, symbol, exchange, options_chain_text=alpha_chain_text)
                market_data = alpha_market_data
                # Both supervisor + alpha run in parallel
                supervisor_view, alpha_view = await asyncio.gather(
                    self._run_supervisor_review(
                        activity_payload=review_activity_payload,
                        market_data=market_data,
                        previous_context=previous_context,
                        agent_type=agent_type,
                        model=supervisor_model,
                        cosmos=cosmos,
                        run_id=run_id,
                        parent_trace_id=final_phase_trace_id,
                    ),
                    self._run_alpha_review(
                        activity_payload=review_activity_payload,
                        market_data=alpha_market_data,
                        previous_context=previous_context,
                        agent_type=agent_type,
                        model=alpha_model,
                        review_chain=dual_chain if roll_alternatives is not None else None,
                        cosmos=cosmos,
                        run_id=run_id,
                        parent_trace_id=final_phase_trace_id,
                    ),
                )
                # An alert/roll always runs Alpha on its own merits — never
                # "forced" for provenance purposes, and therefore a due
                # review that legitimately resets the cooldown.
                alpha_run_meta = {
                    "trigger": run_trigger,
                    "forced": False,
                    "status": "ok" if alpha_view is not None else "failed",
                }

                # Persist supervisor result (always)
                if supervisor_view is not None:
                    cosmos.update_activity_field(
                        doc_id=dec_doc["id"],
                        symbol=symbol,
                        field="supervisor_view",
                        value=supervisor_view,
                    )
                    print(f"🛡️ Supervisor [{supervisor_view['challenge_strength']}]: {supervisor_view['one_liner']}")

                # Persist alpha result (conditional)
                if alpha_view is not None:
                    cosmos.update_activity_field(
                        doc_id=dec_doc["id"],
                        symbol=symbol,
                        field="alpha_view",
                        value=alpha_view,
                    )
                    print(f"🔍 Alpha [{alpha_view['opportunity_strength']}]: {alpha_view['one_liner']}")

                # Persist execution-mode provenance (see run_symbol_agent for
                # the full rationale) — always, even when Alpha failed.
                cosmos.update_activity_field(
                    doc_id=dec_doc["id"],
                    symbol=symbol,
                    field="alpha_run",
                    value=alpha_run_meta,
                )

                if self.telegram_notifier:
                    # Extract roll economics for Telegram notification
                    _re = json_data.get("roll_economics") if json_data else None
                    alert_data = {
                        "timestamp": analysis_ts,
                        "symbol": symbol,
                        "exchange": exchange,
                        "action": json_data.get("activity", "ROLL") if json_data else "ROLL",
                        "current_strike": strike,
                        "current_expiration": expiration,
                        "new_strike": json_data.get("new_strike") if json_data else None,
                        "new_expiration": json_data.get("new_expiration") if json_data else None,
                        "underlying_price": json_data.get("underlying_price") if json_data else None,
                        "confidence": json_data.get("confidence") if json_data else None,
                        "assignment_risk": json_data.get("assignment_risk") if json_data else None,
                        "risk_flags": json_data.get("risk_flags") if json_data else None,
                        "buyback_cost": _re.get("buyback_cost") if isinstance(_re, dict) else None,
                        "new_premium": _re.get("new_premium") if isinstance(_re, dict) else None,
                        "net_credit_debit": _re.get("net_credit") if isinstance(_re, dict) else None,
                        "position_id": position_id,
                        **{
                            field: value
                            for field, value in authoritative_identity.items()
                            if value is not None
                        },
                    }
                    # Normalize for templates
                    alert_data["activity"] = alert_data["action"]
                    if roll_alternatives is not None:
                        alert_data["roll_alternatives"] = roll_alternatives
                    alert_data["strike"] = alert_data.get("new_strike") or alert_data.get("current_strike")
                    alert_data["expiration"] = alert_data.get("new_expiration") or alert_data.get("current_expiration")
                    if supervisor_view is not None:
                        alert_data["supervisor_view"] = supervisor_view
                    if alpha_view is not None:
                        alert_data["alpha_view"] = alpha_view
                    self.telegram_notifier.send_alert(
                        symbol=symbol, agent_type=agent_type,
                        alert_data=alert_data, is_roll=True,
                    )
            else:
                # ── Supervisor always runs; Alpha only on prolonged waits ──
                market_data = self._build_market_data_block(data, symbol, exchange)
                alpha_chain_text = self._build_alpha_options_chain(data, agent_type)
                alpha_market_data = self._build_market_data_block(data, symbol, exchange, options_chain_text=alpha_chain_text)
                prolonged_wait = (
                    False
                    if incomplete_quote_wait
                    else self._detect_prolonged_wait(
                        cosmos, symbol, agent_type, position_id=position_id,
                    )
                )
                alpha_run_meta = None

                # incomplete_quote_wait wins over forcing (second-highest
                # precedence, after the buy_tracker _skip_reviews rule):
                # we cannot trust Alpha's economics against a quote we
                # already know is incomplete, so forcing is deliberately
                # blocked and the skip is recorded, not silent.
                if incomplete_quote_wait:
                    if force_alpha:
                        alpha_run_meta = {
                            "trigger": run_trigger,
                            "forced": True,
                            "status": "skipped_incomplete_quotes",
                        }
                    supervisor_view = await self._run_supervisor_review(
                        activity_payload=review_activity_payload,
                        market_data=market_data,
                        previous_context=previous_context,
                        agent_type=agent_type,
                        model=supervisor_model,
                        cosmos=cosmos,
                        run_id=run_id,
                        parent_trace_id=final_phase_trace_id,
                    )
                    alpha_view = None
                    print(f"Logged activity")
                elif prolonged_wait or force_alpha:
                    print(f"⏳ Prolonged WAIT detected for {symbol} ${strike} — triggering supervisor + alpha review")
                    # Both supervisor + alpha run in parallel
                    supervisor_view, alpha_view = await asyncio.gather(
                        self._run_supervisor_review(
                            activity_payload=review_activity_payload,
                            market_data=market_data,
                            previous_context=previous_context,
                            agent_type=agent_type,
                            model=supervisor_model,
                            cosmos=cosmos,
                            run_id=run_id,
                            parent_trace_id=final_phase_trace_id,
                        ),
                        self._run_alpha_review(
                            activity_payload=review_activity_payload,
                            market_data=alpha_market_data,
                            previous_context=previous_context,
                            agent_type=agent_type,
                            model=alpha_model,
                            cosmos=cosmos,
                            run_id=run_id,
                            parent_trace_id=final_phase_trace_id,
                        ),
                    )
                    # Only forced when it ran purely because of force_alpha
                    # — a due prolonged-WAIT review is not "forced" even if
                    # force_alpha also happened to be True, and correctly
                    # resets the cooldown (H1 mitigation).
                    forced = force_alpha and not prolonged_wait
                    alpha_run_meta = {
                        "trigger": run_trigger,
                        "forced": forced,
                        "status": "ok" if alpha_view is not None else "failed",
                    }
                else:
                    # Supervisor runs alone (unconditional)
                    supervisor_view = await self._run_supervisor_review(
                        activity_payload=review_activity_payload,
                        market_data=market_data,
                        previous_context=previous_context,
                        agent_type=agent_type,
                        model=supervisor_model,
                        cosmos=cosmos,
                        run_id=run_id,
                        parent_trace_id=final_phase_trace_id,
                    )
                    alpha_view = None
                    print(f"Logged activity")

                # Persist supervisor result (always)
                if supervisor_view is not None:
                    cosmos.update_activity_field(
                        doc_id=dec_doc["id"],
                        symbol=symbol,
                        field="supervisor_view",
                        value=supervisor_view,
                    )
                    print(f"🛡️ Supervisor [{supervisor_view['challenge_strength']}]: {supervisor_view['one_liner']}")

                # Persist alpha result (conditional)
                if alpha_view is not None:
                    cosmos.update_activity_field(
                        doc_id=dec_doc["id"],
                        symbol=symbol,
                        field="alpha_view",
                        value=alpha_view,
                    )
                    print(f"🔍 Alpha [{alpha_view['opportunity_strength']}]: {alpha_view['one_liner']}")

                # Persist execution-mode provenance whenever Alpha was
                # attempted or deliberately skipped under forcing.
                if alpha_run_meta is not None:
                    cosmos.update_activity_field(
                        doc_id=dec_doc["id"],
                        symbol=symbol,
                        field="alpha_run",
                        value=alpha_run_meta,
                    )

                if prolonged_wait and self.telegram_notifier:
                    has_supervisor_finding = (supervisor_view is not None and
                                              supervisor_view.get("challenge_strength") in ("MODERATE", "STRONG"))
                    has_alpha_finding = (alpha_view is not None and
                                        alpha_view.get("opportunity_strength") in ("MODERATE", "STRONG"))
                    if has_supervisor_finding or has_alpha_finding:
                        self.telegram_notifier.send_prolonged_wait_alert(
                            symbol=symbol,
                            agent_type=agent_type,
                            supervisor_view=supervisor_view,
                            alpha_view=alpha_view,
                            consecutive_waits=self.PROLONGED_WAIT_THRESHOLD,
                            underlying_price=json_data.get("underlying_price") if json_data else None,
                        )

        except Exception as e:
            logger.error(
                "Position monitor FAILED for %s strike=%s exp=%s:\n%s",
                symbol, strike, expiration, traceback.format_exc(),
            )
            print(f"Error monitoring {symbol} ${strike} exp {expiration}: {e}")
            cosmos.write_activity(
                symbol=symbol,
                agent_type=agent_type,
                activity_data={
                    "error": str(e),
                    "symbol": symbol,
                    "exchange": exchange,
                    "current_strike": strike,
                    "current_expiration": expiration,
                    **authoritative_identity,
                    "position_id": position_id,
                    "timestamp": analysis_ts,
                    "is_alert": False,
                    "run_id": run_id,
                },
                timestamp=analysis_ts,
            )

        # ── Run DPS after monitor completes (uses fresh snapshot) ──────
        try:
            if position_id and snapshot_data is not None:
                from .dps_scorer import run_dps_analysis as _run_dps
                _dps_snaps = cosmos.get_position_snapshots(symbol, position_id, limit=200)
                _dps_snaps.reverse()
                _dps_result = _run_dps(
                    symbol=symbol,
                    strike=float(strike),
                    expiration=expiration,
                    option_type=position_type,
                    chain_json=data.get('options_chain', '{}'),
                    snapshots=_dps_snaps,
                    underlying_price=snapshot_data.get("underlying_price"),
                    premium_received=_premium_received,
                    current_timestamp=analysis_ts,
                )
                _dps_score = _dps_result.get("score")
                if _dps_score is not None:
                    cosmos.update_snapshot_dps(
                        symbol, position_id, _dps_score,
                        dps_status=_dps_result.get("status"),
                        dps_score_smoothed=_dps_result.get("score_smoothed"),
                        dps_status_debounced=_dps_result.get("status_debounced"),
                        dps_gap_cross_detected=_dps_result.get("dps_gap_cross_detected"),
                        dps_gap_distance=_dps_result.get("dps_gap_distance"),
                        dps_gap_distance_trend=_dps_result.get("dps_gap_distance_trend"),
                        dps_gap_cross_date=_dps_result.get("dps_gap_cross_date"),
                        dps_gap_warning=_dps_result.get("dps_gap_warning"),
                        expected_expiration=expiration,
                        expected_timestamp=analysis_ts,
                    )
                    print(f"  📊 DPS: {symbol} ${strike} → {_dps_result.get('status', '?')} (score: {_dps_score}, smoothed: {_dps_result.get('score_smoothed')})")
        except Exception as dps_err:
            logger.debug("DPS scoring skipped for %s: %s", symbol, dps_err)

        # ── Telemetry (best-effort, never blocks) ─────────────────
        try:
            total_duration = round(time.time() - run_start, 2)
            fetch_stats = getattr(fetcher, "last_fetch_stats", {})
            for resource, stats in fetch_stats.items():
                cosmos.write_telemetry("tv_fetch", {
                    "symbol": symbol,
                    "resource": resource,
                    "duration_seconds": stats["duration"],
                    "response_size_chars": stats["size"],
                    "error": stats.get("error", False),
                })
            cosmos.write_telemetry("agent_run", {
                "symbol": symbol,
                "agent_type": agent_type,
                "duration_seconds": total_duration,
                "two_phase": True,
            })
        except Exception:
            logger.debug("Telemetry write skipped for %s", symbol)

    async def run_plan_monitor(self, plan: dict, symbol_doc: dict, cosmos) -> dict:
        """Run plan monitor agent for a single action plan."""
        from .options_chain_cache import get_options_chain_cache
        from .plan_monitor_instructions import get_plan_monitor_instructions

        symbol = str(symbol_doc.get("symbol") or plan.get("symbol") or "").upper()
        if not symbol:
            raise ValueError("Plan monitor requires a symbol")

        plan_id = str(plan.get("id") or "")
        if not plan_id:
            raise ValueError("Plan monitor requires a plan id")
        plan_type = str(plan.get("plan_type") or "").strip().lower()
        active_positions = [
            position for position in symbol_doc.get("positions", [])
            if position.get("status") == "active"
        ]
        previous_notes = [
            {
                "timestamp": note.get("timestamp"),
                "note": note.get("note"),
            }
            for note in plan.get("agent_notes", [])[-5:]
            if isinstance(note, dict)
        ]

        enrichment = symbol_doc.get("enrichment") or {}
        enrichment_context = {
            "price": (enrichment.get("metrics") or {}).get("current_price"),
            "momentum": enrichment.get("momentum"),
            "entry_tag": enrichment.get("entry_tag"),
            "dgi_score": enrichment.get("quality_score"),
            "tech_timing_trend": self._build_tech_timing_trend(symbol, cosmos) or None,
            "technicals": enrichment.get("technicals", {}),
            "full_enrichment": enrichment,
        }

        option_type = None
        if "sell_put" in plan_type:
            option_type = "put"
        elif "sell_call" in plan_type:
            option_type = "call"
        elif "roll" in plan_type:
            active_types = {
                str(position.get("type", "")).lower()
                for position in active_positions
                if position.get("type")
            }
            if len(active_types) == 1:
                only_type = next(iter(active_types))
                if only_type in {"call", "put"}:
                    option_type = only_type

        options_chain_text = "(not relevant for this plan type)"
        volatility_block = ""
        if option_type or "roll" in plan_type:
            try:
                # fetch_all also computes the IV/HV volatility context and is
                # cache-backed, so this avoids a second chain load.
                _vdata = await get_shared_provider().fetch_all(symbol)
                options_chain_text = self._format_options_chain(
                    _vdata.get("options_chain", ""),
                    symbol,
                    option_type=option_type,
                )
                volatility_block = self._volatility_text(
                    _vdata, cosmos.get_next_earnings_date(symbol),
                )
            except Exception as exc:
                logger.warning("Plan monitor options chain fetch failed for %s: %s", symbol, exc)
                options_chain_text = json.dumps({"error": str(exc)})

        volatility_section = f"\n## VOLATILITY\n{volatility_block}\n" if volatility_block else ""

        prompt = f"""Analyze this action plan for {symbol}.

## ACTION PLAN
```json
{json.dumps({
    "id": plan_id,
    "symbol": symbol,
    "title": plan.get("title", ""),
    "objective": plan.get("objective", ""),
    "conditions": plan.get("conditions", ""),
    "type": plan.get("plan_type", "other"),
    "status": plan.get("status", "planned"),
    "priority": plan.get("priority", "medium"),
    "previous_notes": previous_notes,
}, indent=2, default=str)}
```

## SYMBOL ENRICHMENT
```json
{json.dumps(enrichment_context, indent=2, default=str)}
```
{volatility_section}
## ACTIVE POSITIONS
```json
{json.dumps(active_positions, indent=2, default=str)}
```

## OPTIONS CHAIN
{options_chain_text}

Respond in the required JSON format only."""

        agent = Agent(
            client=self._get_client(self._plan_monitor_model, "plan_monitor"),
            name="PlanMonitorAgent",
            instructions=get_plan_monitor_instructions(),
        )
        _pm_start = time.time()
        result = await agent.run(prompt)
        response_text = result.text or str(result)
        parsed = self._try_extract_any_json_object(response_text)

        self._record_trace(
            cosmos,
            agent_type="plan_monitor",
            symbol=symbol,
            system_prompt=get_plan_monitor_instructions(),
            user_message=prompt,
            response_text=response_text,
            model=self._plan_monitor_model,
            parsed=parsed if isinstance(parsed, dict) else None,
            phase="plan_monitor",
            duration_seconds=round(time.time() - _pm_start, 2),
            error=None if parsed is not None else "invalid_json",
        )

        if parsed is None:
            raise ValueError(f"Plan monitor returned invalid JSON for {symbol}: {response_text[:300]}")

        note = str(parsed.get("note", "")).strip()
        alert_level = str(parsed.get("alert_level", "none")).strip().lower()
        if alert_level not in {"none", "info", "action_recommended"}:
            alert_level = "info"

        recommended_status_change = parsed.get("recommended_status_change")
        if recommended_status_change not in (None, "completed"):
            recommended_status_change = None

        output = {
            "note": note,
            "alert_level": alert_level,
            "conditions_met": bool(parsed.get("conditions_met", False)),
            "recommended_status_change": recommended_status_change,
            "symbol": symbol,
            "plan_id": plan_id,
        }

        cosmos.add_plan_note(
            symbol, plan_id, note,
            alert_level=alert_level,
            conditions_met=output["conditions_met"],
            recommended_status_change=recommended_status_change,
        )
        return output

    async def run_summary_agent(
        self,
        cosmos: CosmosDBService,
        telegram_notifier,
        activity_count: int = 3,
        model: str = None,
        max_age_hours: int = 24,
    ):
        """Generate and send daily portfolio summary via Telegram.

        Args:
            cosmos: CosmosDBService instance
            telegram_notifier: TelegramNotifier instance
            activity_count: Number of recent activities per symbol (default: 3)
            max_age_hours: Only include activities newer than this many hours, so
                stale analyses (old price/earnings/delta) never reach the summary.
                Symbols without a fresh activity still appear via the portfolio
                overview, just without stale specifics (default: 24).
        """
        from .summary_instructions import TV_SUMMARY_INSTRUCTIONS

        logger.info("="*70)
        logger.info("Summary Agent - Starting execution")
        logger.info("  Activity count per symbol: %d", activity_count)
        logger.info("  Max activity age (hours): %s", max_age_hours)

        # Gate check: skip if Telegram is not enabled
        if telegram_notifier is None:
            logger.info("Summary agent skipped — Telegram notifier not configured")
            print("⏭️  Summary agent skipped — Telegram notifier not configured")
            return

        # Check if Telegram is actually enabled via credentials
        creds = telegram_notifier._get_credentials()
        if creds is None:
            logger.info("Summary agent skipped — Telegram notifications disabled")
            print("⏭️  Summary agent skipped — Telegram notifications disabled")
            return

        logger.info("Telegram notifier configured - proceeding with summary")
        print("\n" + "="*70)
        print("📊 DAILY PORTFOLIO SUMMARY AGENT")
        print("="*70)

        try:
            import json

            # ── 1. Load all symbol configs for portfolio context ──
            all_symbols = cosmos.list_symbols()
            logger.info("Loaded %d symbol configs", len(all_symbols))

            # Build closed position IDs and portfolio structure
            closed_position_ids: set = set()
            paused_symbols: set = set()
            portfolio = {
                "active_calls": [],
                "active_puts": [],
                "watching_calls": [],
                "watching_puts": [],
            }

            for sym_doc in all_symbols:
                sym = sym_doc.get("symbol", "?")
                wl = sym_doc.get("watchlist", {})
                positions = sym_doc.get("positions", [])

                # Track symbols whose watchlist is paused so we don't repeat
                # their stale pre-pause activities day after day.
                paused = is_watchlist_paused(sym_doc)
                if paused:
                    paused_symbols.add(sym)

                # Track closed position IDs for activity filtering
                for p in positions:
                    if p.get("status") != "active":
                        pid = p.get("position_id")
                        if pid:
                            closed_position_ids.add(pid)

                # Active positions (only active, never closed)
                active_calls = [p for p in positions
                                if p.get("status") == "active"
                                and p.get("type") == "call"]
                active_puts = [p for p in positions
                               if p.get("status") == "active"
                               and p.get("type") == "put"]

                if active_calls:
                    portfolio["active_calls"].append({
                        "symbol": sym,
                        "positions": [
                            {"strike": p.get("strike"),
                             "expiration": p.get("expiration"),
                             "position_id": p.get("position_id")}
                            for p in active_calls
                        ],
                    })
                if active_puts:
                    portfolio["active_puts"].append({
                        "symbol": sym,
                        "positions": [
                            {"strike": p.get("strike"),
                             "expiration": p.get("expiration"),
                             "position_id": p.get("position_id")}
                            for p in active_puts
                        ],
                    })

                # Watchlist / following (only if enabled AND not paused).
                # Paused watchlist symbols generate no fresh activities, so
                # including them would just repeat stale data every day.
                if wl.get("covered_call") and not paused:
                    portfolio["watching_calls"].append(sym)
                if wl.get("cash_secured_put") and not paused:
                    portfolio["watching_puts"].append(sym)

            logger.info(
                "Portfolio: %d active-call symbols, %d active-put symbols, "
                "%d watching-calls, %d watching-puts, %d closed position IDs",
                len(portfolio["active_calls"]),
                len(portfolio["active_puts"]),
                len(portfolio["watching_calls"]),
                len(portfolio["watching_puts"]),
                len(closed_position_ids),
            )

            # ── 2. Fetch recent activities and filter closed positions ──
            logger.info("Fetching recent activities from CosmosDB (limit=%d per symbol)", activity_count)
            since = None
            if max_age_hours and max_age_hours > 0:
                since = (datetime.now(timezone.utc)
                         - timedelta(hours=max_age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                logger.info("Excluding activities older than %s (%dh cutoff)", since, max_age_hours)
            activities_by_symbol = cosmos.get_recent_activities_by_symbol(
                limit_per_symbol=activity_count,
                since=since,
            )

            # Filter out activities linked to closed positions
            if closed_position_ids:
                for sym, acts in list(activities_by_symbol.items()):
                    filtered = [a for a in acts
                                if a.get("position_id") not in closed_position_ids]
                    if filtered:
                        activities_by_symbol[sym] = filtered
                    else:
                        del activities_by_symbol[sym]

            # Drop stale watchlist activities for paused symbols. Their
            # covered_call/cash_secured_put/buy_tracker analyses are frozen at
            # the pre-pause snapshot (agents skip paused symbols), so feeding
            # them would repeat the same old data every day. Position monitors
            # keep running on paused symbols, so those activities stay.
            if paused_symbols:
                _watchlist_agents = {"covered_call", "cash_secured_put", "buy_tracker"}
                for sym in list(activities_by_symbol.keys()):
                    if sym not in paused_symbols:
                        continue
                    kept = [a for a in activities_by_symbol[sym]
                            if a.get("agent_type") not in _watchlist_agents]
                    if kept:
                        activities_by_symbol[sym] = kept
                    else:
                        del activities_by_symbol[sym]

            has_activities = bool(activities_by_symbol)
            has_portfolio = (portfolio["active_calls"] or portfolio["active_puts"]
                            or portfolio["watching_calls"] or portfolio["watching_puts"])

            if not has_activities and not has_portfolio:
                logger.info("No activities or portfolio data — summary agent has nothing to report")
                print("ℹ️  No activities or portfolio data — nothing to summarize")
                return

            logger.info("Loaded activities for %d symbol(s)", len(activities_by_symbol))
            print(f"📋 Loaded activities for {len(activities_by_symbol)} symbol(s)")

            portfolio_text = json.dumps(portfolio, indent=2, default=str)
            activities_text = json.dumps(activities_by_symbol, indent=2, default=str) if has_activities else "{}"

            logger.info("Building prompt with portfolio (%d chars) + activities (%d chars)",
                        len(portfolio_text), len(activities_text))

            # ── 3. Build the prompt ──
            prompt = f"""{TV_SUMMARY_INSTRUCTIONS}

## PORTFOLIO OVERVIEW

The following shows ALL active (open) positions and ALL symbols on the watchlist (following).
Use this to determine which symbols belong in each section.
All positions are SOLD (short) options — sold calls and sold puts.

```json
{portfolio_text}
```

## RECENT ACTIVITIES DATA

The following is a dictionary of recent activities grouped by symbol (newest first).
Only includes activities for active (open) positions — closed positions are excluded.

```json
{activities_text}
```

Generate your 3-line summaries now. Output plain text only — no JSON, no code blocks.
Every symbol listed in the portfolio overview MUST appear in the corresponding section, even if there are no recent activities for it.
"""

            # Run the agent
            agent = Agent(
                name="SummaryAgent",
                client=self._get_client(model, "summary"),
            )
            print("🤖 Running summary agent...")
            logger.info("Invoking Agent with %d symbols", len(activities_by_symbol))

            run_start = time.time()
            response = await agent.run(prompt)
            run_duration = round(time.time() - run_start, 2)

            logger.info("Agent response received in %.2fs", run_duration)

            # Extract the summary text
            summary_text = response.text.strip()

            if not summary_text:
                logger.warning("Summary agent returned empty response")
                print("⚠️  Summary agent returned empty response")
                return

            logger.info("Summary text extracted (%d chars)", len(summary_text))
            print(f"✅ Summary generated ({run_duration}s)")
            print("\n" + "-"*70)
            print(summary_text)
            print("-"*70 + "\n")

            # Send to Telegram
            print("📤 Sending summary to Telegram...")
            logger.info("Preparing Telegram message...")
            header = "📊 <b>Daily Portfolio Summary</b>\n\n"
            telegram_message = header + "<pre>" + summary_text + "</pre>"

            logger.info("Sending message to Telegram (length=%d chars)", len(telegram_message))
            success = telegram_notifier.send_message(telegram_message)

            if success:
                logger.info("Summary sent to Telegram successfully")
                print("✅ Summary sent to Telegram")
            else:
                logger.warning("Failed to send summary to Telegram")
                print("❌ Failed to send summary to Telegram")

            # Telemetry (best-effort)
            try:
                logger.debug("Writing telemetry data to CosmosDB")
                cosmos.write_telemetry("agent_run", {
                    "symbol": "ALL",
                    "agent_type": "summary",
                    "duration_seconds": run_duration,
                    "symbols_count": len(activities_by_symbol),
                })
                logger.debug("Telemetry written successfully")
            except Exception as telem_err:
                logger.debug("Telemetry write skipped for summary agent: %s", str(telem_err))

        except Exception as e:
            logger.error("Summary agent failed: %s", str(e), exc_info=True)
            print(f"❌ Summary agent failed: {str(e)}")

        logger.info("Summary Agent - Completed execution")
        logger.info("="*70)
        print("="*70 + "\n")

    async def run_report_agent(
        self,
        symbol: str,
        exchange: str,
        context_text: str,
        cosmos: CosmosDBService,
        cached_resources: list | None = None,
        model: str = None,
    ) -> str:
        """Generate a comprehensive position/situation report for a symbol.

        Uses Agent to produce a structured markdown report from
        pre-gathered context (market data + CosmosDB activities).

        Args:
            symbol: Ticker symbol (e.g. "AAPL")
            exchange: Exchange code (e.g. "NASDAQ")
            context_text: Pre-built context string with all data
            cosmos: CosmosDBService for storing the report
            cached_resources: Resources served from cache

        Returns:
            The generated markdown report text.
        """
        from .report_instructions import TV_REPORT_INSTRUCTIONS

        analysis_ts = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)

        logger.info("Starting report agent for %s", symbol)
        print(f"\n--- Generating report for {symbol} ---")

        run_start = time.time()

        message = f"""Generate a comprehensive situation report for {symbol} (exchange: {exchange}).

=== AVAILABLE DATA ===

{context_text}

=== END OF DATA ===

Current UTC timestamp: {analysis_ts}
All market data has been pre-fetched above. Do NOT use any browser tools — analyze the data provided and generate your report."""

        _skills = self._get_skills_provider(["data-source"])
        agent = Agent(
            client=self._get_client(model, "report"),
            name="ReportAgent",
            instructions=TV_REPORT_INSTRUCTIONS,
            context_providers=[_skills] if _skills else None,
        )
        result = await agent.run(message)
        report_text = result.text or str(result)

        run_duration = round(time.time() - run_start, 2)
        logger.info("Report agent completed for %s in %.2fs (%d chars)",
                     symbol, run_duration, len(report_text))
        print(f"✅ Report generated ({run_duration}s, {len(report_text)} chars)")

        # Persist report to CosmosDB
        cosmos.write_report(
            symbol=symbol,
            report_markdown=report_text,
            cached_resources=cached_resources or [],
            timestamp=analysis_ts,
        )

        # Telemetry (best-effort)
        try:
            cosmos.write_telemetry("agent_run", {
                "symbol": symbol,
                "agent_type": "report",
                "duration_seconds": run_duration,
            })
        except Exception:
            logger.debug("Telemetry write skipped for report agent")

        return report_text

    async def run_forecast_report_chat(
        self,
        *,
        symbol: str,
        prompt,
    ) -> str:
        """Generate one ephemeral forecast-history report/chat response."""
        run_start = time.time()
        logger.info(
            "Starting forecast report chat symbol=%s mode=%s function_id=%s",
            symbol,
            prompt.mode,
            "forecast_report_chat",
        )
        deployment = self._resolve_model_deployment(
            model=None,
            function_id="forecast_report_chat",
        )
        options = temperature_options(deployment, prompt.temperature)
        client = self._get_client(model=None, function_id="forecast_report_chat")
        if prompt.mode == "follow_up":
            reply = await run_contextual_chat(
                client=client, name="ForecastReportChatAgent",
                instructions=prompt.instructions, message=prompt.message, options=options,
            )
        else:
            agent = Agent(
                client=client, name="ForecastReportChatAgent", instructions=prompt.instructions,
            )
            result = await agent.run(prompt.message, options=options)
            reply = (result.text or str(result)).strip()
        logger.info(
            "Forecast report chat completed symbol=%s mode=%s duration=%.2fs "
            "output_chars=%d function_id=%s",
            symbol,
            prompt.mode,
            time.time() - run_start,
            len(reply),
            "forecast_report_chat",
        )
        return reply

    async def run_option_timing_explain(self, *, symbol: str, prompt) -> str:
        """Explain one saved timing point without tools or score changes."""
        from src.option_timing_explain_instructions import FUNCTION_ID, MAX_OUTPUT_CHARS

        run_start = time.time()
        agent = Agent(
            client=self._get_client(model=None, function_id=FUNCTION_ID),
            name="OptionTimingExplainAgent",
            instructions=prompt.instructions,
        )
        deployment = self._resolve_model_deployment(model=None, function_id=FUNCTION_ID)
        options = {
            "max_tokens": prompt.max_completion_tokens,
            **temperature_options(deployment, prompt.temperature),
        }
        result = await agent.run(prompt.message, options=options)
        reply = getattr(result, "text", None)
        if not isinstance(reply, str) or not reply.strip():
            raise RuntimeError("The configured model returned an empty response")
        reply = reply.strip()
        if len(reply) > MAX_OUTPUT_CHARS:
            raise RuntimeError("The configured model response exceeded the output limit")
        logger.info(
            "Option timing explanation completed function_id=%s symbol=%s side=%s "
            "duration=%.2fs output_chars=%d",
            FUNCTION_ID, symbol, prompt.side, time.time() - run_start, len(reply),
        )
        return reply

    # ------------------------------------------------------------------
    # API Chat Agent (MCP-backed general business-data assistant)
    # ------------------------------------------------------------------

    async def run_api_chat(
        self,
        *,
        prompt,
        mcp_url: str,
        financial_news_mcp_url: str | None = None,
    ) -> str:
        """Generate one API Chat response using live MCP tools for business data.

        ``mcp_url`` must point at the internal-only oil-mcp Container App
        (e.g. ``https://<mcp-fqdn>/mcp``). Raises ``RuntimeError`` wrapping
        any MCP connectivity failure so the route layer can surface a clear
        503 instead of a generic 500. News is optional: failed discovery leaves
        business tools available and explicitly tells the agent news is unavailable.
        """
        run_start = time.time()
        logger.info("Starting API chat function_id=%s", "api_chat")
        try:
            async with chat_mcp_tools(
                prompt.instructions, mcp_url=mcp_url,
                financial_news_mcp_url=financial_news_mcp_url,
            ) as (tools, instructions):
                agent = Agent(
                    client=self._get_client(model=None, function_id="api_chat"),
                    name="ApiChatAgent",
                    instructions=instructions,
                    tools=tools,
                )
                deployment = self._resolve_model_deployment(model=None, function_id="api_chat")
                options = temperature_options(deployment, prompt.temperature)
                result = await agent.run(prompt.message, options=options)
        except Exception as exc:
            logger.exception("API chat MCP tool invocation failed")
            raise RuntimeError("Chat MCP server or model is unavailable") from exc
        reply = (result.text or str(result)).strip()
        logger.info(
            "API chat completed duration=%.2fs output_chars=%d function_id=%s",
            time.time() - run_start,
            len(reply),
            "api_chat",
        )
        return reply

    # ------------------------------------------------------------------
    # Technical Analysis Agent
    # ------------------------------------------------------------------

    async def run_technical_analysis_agent(
        self,
        symbol: str,
        exchange: str,
        context_text: str,
        cosmos: CosmosDBService,
        cached_resources: list | None = None,
        model: str = None,
    ) -> str:
        """Generate a detailed technical analysis for a symbol.

        Uses Agent to produce a structured markdown analysis from
        pre-gathered market data (technicals, overview, forecast, dividends).

        Args:
            symbol: Ticker symbol (e.g. "AAPL")
            exchange: Exchange code (e.g. "NASDAQ")
            context_text: Pre-built context string with all data
            cosmos: CosmosDBService for storing the analysis
            cached_resources: Resources served from cache

        Returns:
            The generated markdown analysis text.
        """
        from .technical_analysis_instructions import TECHNICAL_ANALYSIS_INSTRUCTIONS

        analysis_ts = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)

        logger.info("Starting technical analysis agent for %s", symbol)
        print(f"\n--- Generating technical analysis for {symbol} ---")

        run_start = time.time()

        message = f"""Generate a comprehensive technical analysis for {symbol} (exchange: {exchange}).

=== AVAILABLE DATA ===

{context_text}

=== END OF DATA ===

Current UTC timestamp: {analysis_ts}
All market data has been pre-fetched above. Please analyze this data and generate your analysis."""

        _skills = self._get_skills_provider(["data-source"])
        agent = Agent(
            client=self._get_client(model, "technical_analysis"),
            name="TechnicalAnalysisAgent",
            instructions=TECHNICAL_ANALYSIS_INSTRUCTIONS,
            context_providers=[_skills] if _skills else None,
        )
        result = await agent.run(message)
        analysis_text = result.text or str(result)

        run_duration = round(time.time() - run_start, 2)
        logger.info("Technical analysis agent completed for %s in %.2fs (%d chars)",
                     symbol, run_duration, len(analysis_text))
        print(f"✅ Technical analysis generated ({run_duration}s, {len(analysis_text)} chars)")

        # Persist to CosmosDB
        cosmos.write_technical_analysis(
            symbol=symbol,
            analysis_markdown=analysis_text,
            cached_resources=cached_resources or [],
            timestamp=analysis_ts,
        )

        # Telemetry (best-effort)
        try:
            cosmos.write_telemetry("agent_run", {
                "symbol": symbol,
                "agent_type": "technical_analysis",
                "duration_seconds": run_duration,
            })
        except Exception:
            logger.debug("Telemetry write skipped for technical analysis agent")

        return analysis_text

    def _apply_selected_contract_to_result(self, result: dict, selected_contract: dict) -> None:
        """Apply selected contract fields to top-level result and activity_data fields.

        Updates canonical fields (strike, expiration, premium, delta) in both the result dict
        and activity_data to match the selected_contract. This ensures downstream consumers
        (persistence, status endpoint, UI) always see coherent data.

        Args:
            result: Result dict to update in-place
            selected_contract: Contract dict with strike, expiration, premium, delta from D4-normalized chain
        """
        if not selected_contract:
            return

        # Update top-level result fields (these become the canonical contract coordinates)
        if "strike" in selected_contract:
            result["strike"] = selected_contract["strike"]
        if "expiration" in selected_contract:
            result["expiration"] = selected_contract["expiration"]

        # Add/update premium and delta (not in initial result schema, but needed for status/persistence)
        if "premium" in selected_contract:
            result["premium"] = selected_contract["premium"]
        if "delta" in selected_contract:
            result["delta"] = selected_contract["delta"]

        # Update activity_data if it exists (this is what gets persisted to Cosmos)
        activity_data = result.get("activity_data")
        if activity_data and isinstance(activity_data, dict):
            # Ensure activity_data is mutable (make a copy if needed)
            if not isinstance(activity_data, dict) or id(activity_data) == id(result.get("activity_data")):
                # It's already mutable and in result, update in place
                pass

            # Update contract coordinates in activity_data for persistence
            if "strike" in selected_contract:
                activity_data["strike"] = selected_contract["strike"]
            if "expiration" in selected_contract:
                activity_data["expiration"] = selected_contract["expiration"]
            if "premium" in selected_contract:
                activity_data["premium"] = selected_contract["premium"]
            if "delta" in selected_contract:
                activity_data["delta"] = selected_contract["delta"]
            activity_data["activity"] = result["activity"]

    async def run_contract_validation(
        self,
        symbol: str,
        side: str,
        strike: float,
        expiration: str,
        evidence_snapshot: dict,
        cosmos: CosmosDBService,
        context_provider: ContextProvider,
        model: str = None,
        supervisor_model: str = None,
        alpha_model: str = None,
        chain_context_text: str = "",
        validated_alternative_callback=None,
    ) -> dict:
        """Run exact-contract validation for a preselected Best Options contract.

        Validates one specific contract (symbol/side/strike/expiration) using an
        immutable evidence snapshot assembled by the caller. Infers agent_type
        strictly from side (call → covered_call, put → cash_secured_put), reuses
        existing category skill resolution and system instructions, runs primary
        agent + Supervisor + Alpha under one run_id, and returns a structured
        result suitable for persistence by the integration layer.

        Fail-closed: a SELL alert is eligible only when primary, Supervisor, and
        Alpha all complete successfully and approve. Incomplete/invalid reviews
        return WAIT with validation_status=review_incomplete.

        Args:
            symbol: Normalized ticker symbol
            side: "call" or "put"
            strike: Strike price
            expiration: Expiration date (YYYY-MM-DD)
            evidence_snapshot: Immutable evaluated evidence dict containing:
                - category: str
                - underlying_price: float
                - total_shares: int (for calls)
                - contract_data: dict (bid, ask, delta, iv, oi, etc.)
                - chain_timestamp: str
                - next_earnings_date: str | None
                - ex_dividend_date: str | None
                - atm_iv: float | None
                - volatility: dict | None (IV/HV summary)
                - market_data_text: str (formatted for agent consumption)
            cosmos: CosmosDBService instance
            context_provider: ContextProvider for activity history
            model: Primary agent model override
            supervisor_model: Supervisor model override
            alpha_model: Alpha model override
            chain_context_text: Optional options chain context for Alpha (default: "")
            validated_alternative_callback: Optional callable for D4 validation of
                Alpha's alternative (signature: (chain, side, requested_strike,
                requested_expiration, alternative, category, underlying_price,
                next_earnings_date) -> (is_valid, rejection_reason, normalized_contract))

        Returns:
            dict: Structured result containing:
                - symbol: str
                - agent_type: str ("covered_call" | "cash_secured_put")
                - side: str
                - strike: float
                - expiration: str
                - activity: str (SELL | WAIT | error state)
                - is_alert: bool
                - run_id: str
                - activity_data: dict | None (canonical agent JSON output)
                - rule_evaluation: dict | None
                - primary_trace_id: str | None
                - supervisor_view: dict | None
                - supervisor_trace_id: str | None
                - alpha_view: dict | None
                - alpha_trace_id: str | None
                - validation_status: str (approved | review_incomplete | error)
                - note: str
                - error: str | None
                - timestamp: str (ISO UTC)
                - requested_contract: dict | None (strike, expiration, premium, delta)
                - selected_contract: dict | None (strike, expiration, premium, delta)
                - relaxed_parameter: str | None
                - comparison_rationale: str | None
                - selection_source: str | None ("requested_approved" | "requested_relaxed" | "alpha_alternative")

        Raises:
            ValueError: Invalid evidence_snapshot structure or missing required fields
        """
        # Validate inputs
        if side not in ("call", "put"):
            raise ValueError(f"Invalid side: {side}. Must be 'call' or 'put'.")

        required_evidence = {
            "category", "underlying_price", "contract_data",
            "market_data_text", "chain_timestamp"
        }
        if side == "call":
            required_evidence.add("total_shares")

        missing = required_evidence - set(evidence_snapshot.keys())
        if missing:
            raise ValueError(f"Missing required evidence fields: {missing}")

        # Infer agent_type from side
        agent_type = "covered_call" if side == "call" else "cash_secured_put"

        # Mint run_id for this validation cycle
        run_id = str(uuid4())
        timestamp = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)

        logger.info(
            "Starting contract validation: symbol=%s, side=%s, strike=%s, exp=%s, run_id=%s",
            symbol, side, strike, expiration, run_id
        )

        # Extract evidence
        category = evidence_snapshot["category"]
        underlying_price = evidence_snapshot["underlying_price"]
        contract_data = evidence_snapshot["contract_data"]
        market_data_text = evidence_snapshot["market_data_text"]

        # Build activity context
        previous_context = context_provider.get_context(symbol, agent_type, max_entries=2)

        # Get instructions for the mapped agent type
        from .covered_call_instructions import TV_COVERED_CALL_INSTRUCTIONS
        from .cash_secured_put_instructions import TV_CASH_SECURED_PUT_INSTRUCTIONS

        base_instructions = TV_COVERED_CALL_INSTRUCTIONS if agent_type == "covered_call" else TV_CASH_SECURED_PUT_INSTRUCTIONS

        # Build validation message
        # After full-context parity: market_data_text contains the complete 4-page
        # block + enrichment + volatility + labeled contract evidence section
        cat_key = normalize_category(category).replace("_", " ")
        message = f"""Validate this exact {side.upper()} contract for {symbol}.
Category: {cat_key.title()}
→ Load the **category-params** skill for category-specific thresholds.

=== PRE-FETCHED MARKET DATA ===

{market_data_text}

=== END OF DATA ===

Previous activities for {symbol}:
{previous_context}

Current UTC timestamp: {timestamp}

Analyze this EXACT contract (see VALIDATED CONTRACT EVIDENCE section above)
and output your decision in the required JSON format.
Use the timestamp above in your JSON output; do NOT generate your own."""

        # Initialize result
        result = {
            "symbol": symbol,
            "agent_type": agent_type,
            "side": side,
            "strike": strike,
            "expiration": expiration,
            "activity": "WAIT",
            "is_alert": False,
            "run_id": run_id,
            "rule_evaluation": None,
            "primary_trace_id": None,
            "supervisor_view": None,
            "supervisor_trace_id": None,
            "alpha_view": None,
            "alpha_trace_id": None,
            "validation_status": "error",
            "note": "",
            "error": None,
            "timestamp": timestamp,
            # Chain-aware validation additions
            "requested_contract": None,
            "selected_contract": None,
            "relaxed_parameter": None,
            "comparison_rationale": None,
            "selection_source": None,
        }

        try:
            # Build requested_contract from evidence
            result["requested_contract"] = {
                "strike": strike,
                "expiration": expiration,
                "premium": contract_data.get("bid"),
                "delta": contract_data.get("delta"),
            }

            # Resolve category-specific skill (reuse existing helper)
            _category_skill = self._resolve_category_skill(agent_type, category)
            _skill_names = ["earnings-gate-sell", "data-source", "risk-flags"]
            if _category_skill:
                _skill_names.append(_category_skill)
            _skills = self._get_skills_provider(_skill_names)

            # Run primary agent
            agent = Agent(
                client=self._get_client(model, "analysis"),
                name=f"ContractValidation_{agent_type}",
                instructions=base_instructions,
                context_providers=[_skills] if _skills else None,
            )

            primary_start = time.time()
            primary_response = await agent.run(message)
            primary_duration = time.time() - primary_start

            response_text = primary_response.text or str(primary_response)

            # Parse primary response
            activity_line, activity_data = self._extract_activity_line(symbol, response_text)

            if activity_data is None:
                result["error"] = "Primary agent returned no parseable JSON"
                result["note"] = "Validation failed: could not parse agent response"
                # Record failed primary trace
                self._record_trace(
                    cosmos,
                    agent_type=agent_type,
                    symbol=symbol,
                    system_prompt=base_instructions,
                    user_message=message,
                    response_text=response_text,
                    model=self._resolve_model_deployment(model, "analysis"),
                    parsed=None,
                    phase="contract_validation",
                    duration_seconds=primary_duration,
                    error="no_parseable_json",
                    run_id=run_id,
                    parent_trace_id=None,
                )
                return result

            # Ensure timestamp in activity_data
            activity_data["timestamp"] = timestamp

            # Store canonical agent output for persistence
            result["activity_data"] = activity_data

            # Record primary trace
            primary_trace_id = self._record_trace(
                cosmos,
                agent_type=agent_type,
                symbol=symbol,
                system_prompt=base_instructions,
                user_message=message,
                response_text=response_text,
                model=self._resolve_model_deployment(model, "analysis"),
                parsed=activity_data,
                phase="contract_validation",
                duration_seconds=primary_duration,
                error=None,
                run_id=run_id,
                parent_trace_id=None,
            )
            result["primary_trace_id"] = primary_trace_id

            # Extract activity
            activity = str(activity_data.get("activity", "WAIT")).upper()
            result["activity"] = activity

            # Build rule evaluation
            # After full-context parity: pass enrichment_data from evidence_snapshot
            rule_eval = build_rule_evaluation(
                agent_type=agent_type,
                activity_data=activity_data,
                phase="contract_validation",
                category=category,
                enrichment_data=evidence_snapshot.get("enrichment_data"),
                volatility=evidence_snapshot.get("volatility"),
                next_earnings_date=evidence_snapshot.get("next_earnings_date"),
            )
            result["rule_evaluation"] = rule_eval

            # Determine if alert
            is_alert = activity == "SELL"
            result["is_alert"] = is_alert

            # Run Supervisor review (required)
            supervisor_view = await self._run_supervisor_review(
                activity_payload=activity_data,
                market_data=market_data_text,
                previous_context=previous_context,
                agent_type=agent_type,
                model=supervisor_model or model,
                cosmos=cosmos,
                run_id=run_id,
                parent_trace_id=primary_trace_id,
            )

            if supervisor_view is None:
                # Supervisor failed - fail closed
                result["activity"] = "WAIT"
                result["is_alert"] = False
                result["validation_status"] = "review_incomplete"
                result["note"] = "Validation incomplete: Supervisor review failed"
                return result

            result["supervisor_view"] = supervisor_view
            # Supervisor trace_id is recorded by _run_supervisor_review via _record_trace
            # and returned in supervisor_view - no need to extract it separately

            # Check supervisor approval
            # Supervisor schema emits ORIGINAL_HOLDS (approve) or RECONSIDER (reject)
            supervisor_approved = supervisor_view.get("net_assessment", "").upper() == "ORIGINAL_HOLDS"

            # Run Alpha review (required for validation)
            # Alpha sees the full chain context (if provided) for alternative finding
            alpha_market_data = market_data_text
            if chain_context_text:
                alpha_market_data = market_data_text + "\n\n" + chain_context_text

            alpha_view = await self._run_alpha_review(
                activity_payload={
                    **activity_data,
                    "requested_contract": {
                        "symbol": symbol,
                        "side": side,
                        **result["requested_contract"],
                    },
                },
                market_data=alpha_market_data,
                previous_context=previous_context,
                agent_type=agent_type,
                model=alpha_model or model,
                cosmos=cosmos,
                run_id=run_id,
                parent_trace_id=primary_trace_id,
                is_validation_context=True,
            )

            if alpha_view is None:
                # Alpha failed - fail closed
                result["activity"] = "WAIT"
                result["is_alert"] = False
                result["validation_status"] = "review_incomplete"
                result["note"] = "Validation incomplete: Alpha review failed"
                return result

            result["alpha_view"] = alpha_view
            # Alpha trace_id is recorded by _run_alpha_review via _record_trace

            # =====================================================================
            # Chain-aware validation state machine (Cases A-F from design doc)
            # =====================================================================

            # Extract Alpha's assessment
            alpha_opportunity = alpha_view.get("opportunity_strength", "").upper()
            alpha_alternative = alpha_view.get("alternative", {})
            alpha_relaxed_param = alpha_view.get("relaxed_parameter", "none")

            # Determine if Alpha found a better alternative
            alpha_has_alternative = (
                alpha_opportunity in ("STRONG", "MODERATE")
                and alpha_alternative.get("strike") is not None
                and alpha_alternative.get("expiration") is not None
            )

            # Initialize selected contract as requested (may be overridden)
            selected_contract = result["requested_contract"].copy()
            relaxed_parameter = None
            comparison_rationale = None
            selection_source = "requested_approved"

            # Case E: Supervisor RECONSIDER is terminal WAIT
            if not supervisor_approved:
                result["activity"] = "WAIT"
                result["is_alert"] = False
                result["validation_status"] = "review_incomplete"
                result["note"] = "Supervisor recommended RECONSIDER — contract validation failed"
                result["selected_contract"] = selected_contract
                result["relaxed_parameter"] = None
                result["comparison_rationale"] = None
                result["selection_source"] = None
                return result

            try:
                same_requested_contract = (
                    alpha_has_alternative
                    and float(alpha_alternative["strike"]) == float(strike)
                    and alpha_alternative["expiration"] == expiration
                )
            except (TypeError, ValueError):
                same_requested_contract = False
            requested_relaxation_options = {}
            if same_requested_contract:
                explained_relaxation = (
                    alpha_relaxed_param in RELAXABLE_PARAMETERS
                    and all(
                        isinstance(value, str) and value.strip()
                        for value in (
                            alpha_view.get("parameter_detail"),
                            alpha_alternative.get("rationale"),
                            alpha_alternative.get("trade_off"),
                        )
                    )
                )
                if not explained_relaxation:
                    result["activity"] = "WAIT"
                    result["is_alert"] = False
                    result["validation_status"] = "review_incomplete"
                    result["note"] = "Requested-contract relaxation missing a soft parameter or explanation"
                    result["selected_contract"] = selected_contract
                    return result
                requested_relaxation_options["requested_relaxation"] = alpha_relaxed_param

            # Primary decision from agent
            primary_said_sell = (activity == "SELL")

            # Case A: Primary=SELL, Supervisor=ORIGINAL_HOLDS, Alpha=NONE
            # Traditional exact approval - all three agree on the requested contract
            if primary_said_sell and alpha_opportunity == "NONE":
                result["activity"] = "SELL"
                result["is_alert"] = True
                result["validation_status"] = "approved"
                result["note"] = "Contract validated: unanimous approval (requested contract)"
                result["selected_contract"] = selected_contract
                result["relaxed_parameter"] = None
                result["comparison_rationale"] = alpha_alternative.get("rationale", "")
                result["selection_source"] = "requested_approved"
                return result

            # Case B: Primary=SELL, Supervisor=ORIGINAL_HOLDS, Alpha=STRONG/MODERATE with alternative
            # Alpha found a better alternative, but primary already approved requested contract
            # Also handles incomplete alternatives: treat as NONE/endorsement and SELL requested
            if primary_said_sell and (alpha_has_alternative or alpha_opportunity in ("STRONG", "MODERATE")):
                # Try D4 validation via callback if provided and alternative is complete
                alternative_is_valid = False
                d4_rejection_reason = None
                normalized_alternative = None

                if alpha_has_alternative and validated_alternative_callback:
                    try:
                        alternative_is_valid, d4_rejection_reason, normalized_alternative = validated_alternative_callback(
                            side=side,
                            requested_strike=strike,
                            requested_expiration=expiration,
                            alternative=alpha_alternative,
                            category=category,
                            underlying_price=underlying_price,
                            next_earnings_date=evidence_snapshot.get("next_earnings_date"),
                            **requested_relaxation_options,
                        )
                    except Exception as e:
                        logger.warning("D4 validation callback failed: %s", e)
                        alternative_is_valid = False
                        d4_rejection_reason = f"callback_error: {e}"
                elif not alpha_has_alternative:
                    # Incomplete alternative (STRONG/MODERATE but missing strike/expiration)
                    d4_rejection_reason = "incomplete_alternative"
                    logger.info("Alpha STRONG/MODERATE but alternative incomplete — endorsing requested contract")

                if alternative_is_valid and normalized_alternative:
                    # Alpha's alternative passed D4 - use it
                    selected_contract = {
                        "strike": normalized_alternative.get("strike", alpha_alternative.get("strike")),
                        "expiration": normalized_alternative.get("expiration", alpha_alternative.get("expiration")),
                        "premium": normalized_alternative.get("bid", alpha_alternative.get("premium")),
                        "delta": normalized_alternative.get("delta", alpha_alternative.get("delta")),
                    }
                    relaxed_parameter = alpha_relaxed_param
                    comparison_rationale = alpha_alternative.get("rationale", "")
                    selection_source = "requested_relaxed" if same_requested_contract else "alpha_alternative"
                    result["note"] = (
                        "Alpha recommended a validated relaxation of the requested contract"
                        if same_requested_contract
                        else "Alpha improved on approved contract (alternative validated)"
                    )
                else:
                    # D4 failed or incomplete - fall back to requested contract (still valid, primary approved it)
                    logger.info(
                        "Alpha alternative failed D4 validation (%s) — using requested contract",
                        d4_rejection_reason or "unknown"
                    )
                    result["note"] = f"Alpha alternative rejected ({d4_rejection_reason}) — using requested contract"

                result["activity"] = "SELL"
                result["is_alert"] = True
                result["validation_status"] = "approved"
                result["selected_contract"] = selected_contract
                result["relaxed_parameter"] = relaxed_parameter
                result["comparison_rationale"] = comparison_rationale
                result["selection_source"] = selection_source
                # Apply selected contract to top-level fields
                self._apply_selected_contract_to_result(result, selected_contract)
                return result

            # Case C: Primary=WAIT, Alpha=STRONG/MODERATE with valid alternative
            # Alpha rescues a WAIT by finding a viable alternative
            if not primary_said_sell and alpha_has_alternative:
                # Try D4 validation via callback if provided
                alternative_is_valid = False
                d4_rejection_reason = None
                normalized_alternative = None

                if validated_alternative_callback:
                    try:
                        alternative_is_valid, d4_rejection_reason, normalized_alternative = validated_alternative_callback(
                            side=side,
                            requested_strike=strike,
                            requested_expiration=expiration,
                            alternative=alpha_alternative,
                            category=category,
                            underlying_price=underlying_price,
                            next_earnings_date=evidence_snapshot.get("next_earnings_date"),
                            **requested_relaxation_options,
                        )
                    except Exception as e:
                        logger.warning("D4 validation callback failed: %s", e)
                        alternative_is_valid = False
                        d4_rejection_reason = f"callback_error: {e}"

                if alternative_is_valid and normalized_alternative:
                    # Alpha's alternative passed D4 - use it for SELL
                    selected_contract = {
                        "strike": normalized_alternative.get("strike", alpha_alternative.get("strike")),
                        "expiration": normalized_alternative.get("expiration", alpha_alternative.get("expiration")),
                        "premium": normalized_alternative.get("bid", alpha_alternative.get("premium")),
                        "delta": normalized_alternative.get("delta", alpha_alternative.get("delta")),
                    }
                    relaxed_parameter = alpha_relaxed_param
                    comparison_rationale = alpha_alternative.get("rationale", "")
                    selection_source = "requested_relaxed" if same_requested_contract else "alpha_alternative"

                    result["activity"] = "SELL"
                    result["is_alert"] = True
                    result["validation_status"] = "approved"
                    result["note"] = (
                        "Alpha relaxed the requested contract's blocking criterion (safety validated)"
                        if same_requested_contract
                        else "Alpha rescued WAIT with validated alternative"
                    )
                    result["selected_contract"] = selected_contract
                    result["relaxed_parameter"] = relaxed_parameter
                    result["comparison_rationale"] = comparison_rationale
                    result["selection_source"] = selection_source
                    # Apply selected contract to top-level fields
                    self._apply_selected_contract_to_result(result, selected_contract)
                    return result
                else:
                    # D4 failed - no fallback for Case C (primary was WAIT)
                    logger.info(
                        "Alpha alternative failed D4 validation (%s) — result is WAIT",
                        d4_rejection_reason or "unknown"
                    )
                    result["activity"] = "WAIT"
                    result["is_alert"] = False
                    result["validation_status"] = "review_incomplete"
                    result["note"] = f"Alpha alternative rejected ({d4_rejection_reason}) — no valid contract"
                    result["selected_contract"] = selected_contract
                    result["relaxed_parameter"] = None
                    result["comparison_rationale"] = comparison_rationale
                    result["selection_source"] = None
                    return result

            # Case D: Primary=WAIT, Alpha=NONE or incomplete alternative
            # Everyone agrees this is a WAIT (or Alpha incomplete attempt doesn't change WAIT)
            if not primary_said_sell and (alpha_opportunity == "NONE" or not alpha_has_alternative):
                result["activity"] = "WAIT"
                result["is_alert"] = False
                result["validation_status"] = "approved"
                note_suffix = " (no viable alternative)" if alpha_opportunity == "NONE" else " (incomplete alternative)"
                result["note"] = f"Contract validated: unanimous WAIT{note_suffix}"
                result["selected_contract"] = selected_contract
                result["relaxed_parameter"] = None
                result["comparison_rationale"] = alpha_alternative.get("rationale", "")
                result["selection_source"] = None
                return result

            # Case F: Any review failure (should not reach here, but defensive)
            result["activity"] = "WAIT"
            result["is_alert"] = False
            result["validation_status"] = "review_incomplete"
            result["note"] = "Validation incomplete: unexpected state"
            result["selected_contract"] = selected_contract
            result["relaxed_parameter"] = None
            result["comparison_rationale"] = None
            result["selection_source"] = None

            logger.info(
                "Contract validation complete: symbol=%s, activity=%s, validation_status=%s",
                symbol, result["activity"], result["validation_status"]
            )

            return result

        except Exception as e:
            logger.error("Contract validation error for %s: %s", symbol, e, exc_info=True)
            result["error"] = str(e)
            result["note"] = f"Validation error: {e}"
            result["validation_status"] = "error"
            return result
