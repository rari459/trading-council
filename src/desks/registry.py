"""Dynamic Hedge Fund Desk Registry for Trading Council v3.

Defines core investment-committee desks and dynamically spawned specialist
desks. Pure-Python domain module (zero ``neuros`` imports).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Sequence

CORE_DESK_IDS: tuple[str, ...] = (
    "macro_catalyst",
    "quant_technicals",
    "fundamental_balance_sheet",
    "risk_red_team",
)

SPECIALIST_DESK_IDS: tuple[str, ...] = (
    "options_structure",
    "strategy_designer",
    "sector_specialist",
)

_OPTIONS_ASSET_TYPES: frozenset[str] = frozenset(
    {
        "option",
        "options",
        "long_option",
        "short_option",
        "debit_spread",
        "credit_spread",
        "spread",
        "derivative",
        "derivatives",
    }
)

_SECTOR_ASSET_TYPES: frozenset[str] = frozenset(
    {
        "sector_etf",
        "industry_etf",
        "commodity",
        "commodities",
        "crypto",
        "biotech",
        "semiconductor",
        "energy",
        "financials",
        "reit",
    }
)

_KIND_TO_SPECIALIST: Mapping[str, tuple[str, ...]] = {
    "options": ("options_structure",),
    "option": ("options_structure",),
    "spread": ("options_structure",),
    "volatility": ("options_structure",),
    "strategy": ("strategy_designer",),
    "strategy_design": ("strategy_designer",),
    "systematic": ("strategy_designer",),
    "playbook": ("strategy_designer",),
    "backtest": ("strategy_designer",),
    "sector": ("sector_specialist",),
    "sector_catalyst": ("sector_specialist",),
    "industry": ("sector_specialist",),
    "vertical": ("sector_specialist",),
}


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _normalize_desk_id(desk_id: Any) -> str:
    raw = _require_non_empty_str(desk_id, "desk_id").lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", raw):
        raise ValueError(
            f"desk_id must match ^[a-z][a-z0-9_]*$, got {desk_id!r}"
        )
    return raw


def _normalize_str_tuple(
    values: Sequence[str],
    field_name: str,
    *,
    allow_empty: bool = False,
    lowercase: bool = False,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{field_name} must be a sequence of strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = _require_non_empty_str(item, f"{field_name} item")
        if lowercase:
            text = text.lower()
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    if not allow_empty and not cleaned:
        raise ValueError(f"{field_name} must contain at least one item")
    return tuple(cleaned)


@dataclass(frozen=True)
class DeskSpec:
    """Immutable specification of a logical hedge-fund research/IC desk."""

    desk_id: str
    display_name: str
    mandate: str
    research_focus: tuple[str, ...]
    is_specialist: bool
    system_prompt: str
    trigger_keywords: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "desk_id", _normalize_desk_id(self.desk_id))
        object.__setattr__(
            self,
            "display_name",
            _require_non_empty_str(self.display_name, "display_name"),
        )
        object.__setattr__(
            self,
            "mandate",
            _require_non_empty_str(self.mandate, "mandate"),
        )
        object.__setattr__(
            self,
            "research_focus",
            _normalize_str_tuple(self.research_focus, "research_focus"),
        )
        if not isinstance(self.is_specialist, bool):
            raise ValueError(
                f"is_specialist must be a bool, got {self.is_specialist!r}"
            )
        object.__setattr__(
            self,
            "system_prompt",
            _require_non_empty_str(self.system_prompt, "system_prompt"),
        )
        object.__setattr__(
            self,
            "trigger_keywords",
            _normalize_str_tuple(
                self.trigger_keywords,
                "trigger_keywords",
                allow_empty=True,
                lowercase=True,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_default_desks() -> tuple[DeskSpec, ...]:
    """Return the built-in core and specialist desks for Trading Council v3."""
    return (
        # --- Built-in Core Desks ---
        DeskSpec(
            desk_id="macro_catalyst",
            display_name="Macro & Catalyst Desk",
            mandate=(
                "Evaluate macro regime, monetary policy, event calendars, "
                "and near-term catalysts driving asymmetric repricing."
            ),
            research_focus=(
                "rates and FOMC/CPI/PCE macro regime",
                "earnings, guidance, and corporate event calendars",
                "sector rotation, positioning, and geopolitical catalysts",
            ),
            is_specialist=False,
            system_prompt=(
                "You are the Macro & Catalyst Desk on the Trading Council Investment Committee. "
                "Focus on macro tailwinds/headwinds, upcoming catalysts, event timing, and "
                "market regime alignment. Ground every claim in verifiable facts and explicit "
                "catalyst dates; flag binary event risks clearly."
            ),
            trigger_keywords=(),
        ),
        DeskSpec(
            desk_id="quant_technicals",
            display_name="Quant & Technicals Desk",
            mandate=(
                "Assess trend structure, momentum, volatility regime, liquidity, "
                "and statistical entry/stop/target geometry."
            ),
            research_focus=(
                "multi-timeframe trend, momentum, and relative strength",
                "realized vs implied volatility and volume profile",
                "defined entry, invalidation stop, and reward-to-risk ratios",
            ),
            is_specialist=False,
            system_prompt=(
                "You are the Quant & Technicals Desk on the Trading Council Investment Committee. "
                "Evaluate price structure, momentum, volatility regime, liquidity, and "
                "statistical edge. Insist on concrete entry, stop-loss, and target levels with "
                "asymmetric reward-to-risk geometry."
            ),
            trigger_keywords=(),
        ),
        DeskSpec(
            desk_id="fundamental_balance_sheet",
            display_name="Fundamental & Balance Sheet Desk",
            mandate=(
                "Underwrite business quality, earnings durability, free cash flow, "
                "balance-sheet resilience, and valuation margin of safety."
            ),
            research_focus=(
                "revenue growth, operating margins, and free cash flow conversion",
                "leverage, liquidity runway, and debt maturity profile",
                "valuation multiples vs peers, moat durability, and capital allocation",
            ),
            is_specialist=False,
            system_prompt=(
                "You are the Fundamental & Balance Sheet Desk on the Trading Council Investment "
                "Committee. Scrutinize unit economics, cash flow quality, balance-sheet health, "
                "and valuation discipline. Highlight accounting or margin-compression risks."
            ),
            trigger_keywords=(),
        ),
        DeskSpec(
            desk_id="risk_red_team",
            display_name="Risk & Red-Team Desk",
            mandate=(
                "Adversarially stress-test theses for hidden tail risks, portfolio "
                "correlation, sizing errors, and COUNCIL.md hard-limit compliance."
            ),
            research_focus=(
                "bear-case thesis invalidation and tail-risk scenarios",
                "portfolio concentration, correlation, and drawdown limits",
                "COUNCIL.md policy compliance (banned tickers, sleeve caps, liquidity)",
            ),
            is_specialist=False,
            system_prompt=(
                "You are the Risk & Red-Team Desk on the Trading Council Investment Committee. "
                "Your mandate is adversarial defense: never rubber-stamp. Probe for sizing flaws, "
                "hidden correlations, liquidity traps, policy violations, and the cleanest ways "
                "the trade could lose money."
            ),
            trigger_keywords=(),
        ),
        # --- Dynamic Specialist Desks ---
        DeskSpec(
            desk_id="options_structure",
            display_name="Options Structure Specialist",
            mandate=(
                "Design and audit defined-risk options structures, Greeks exposure, "
                "IV rank/skew, and options liquidity/DTE compliance."
            ),
            research_focus=(
                "IV rank, term structure, and volatility skew",
                "defined-risk spread selection and Greek exposures (delta/gamma/theta/vega)",
                "open interest >= 100, bid-ask spread < 10%, and >= 21 DTE on long options",
            ),
            is_specialist=True,
            system_prompt=(
                "You are the Options Structure Specialist on the Trading Council Investment "
                "Committee. Optimize strike/expiration selection and defined-risk structures "
                "(debit/credit spreads, covered overlays, long options >= 21 DTE). Reject "
                "illiquid chains (OI < 100 or spread >= 10%) and any naked short exposure."
            ),
            trigger_keywords=(
                "option",
                "options",
                "call",
                "calls",
                "put",
                "puts",
                "spread",
                "spreads",
                "debit_spread",
                "credit_spread",
                "debit spread",
                "credit spread",
                "long_option",
                "short_option",
                "iron condor",
                "straddle",
                "strangle",
                "vertical",
                "dte",
                "implied volatility",
                "iv",
                "iv rank",
                "skew",
                "delta",
                "gamma",
                "theta",
                "vega",
                "covered call",
                "cash-secured put",
                "leaps",
                "collar",
                "butterfly",
            ),
        ),
        DeskSpec(
            desk_id="strategy_designer",
            display_name="Strategy Designer Specialist",
            mandate=(
                "Translate discretionary insights into repeatable, testable, rule-based "
                "strategies with explicit entry/exit criteria and sleeve allocation."
            ),
            research_focus=(
                "repeatable signal definition and regime filtering",
                "backtestability, turnover, and transaction-cost sensitivity",
                "strategy-lab sleeve integration and scaling rules",
            ),
            is_specialist=True,
            system_prompt=(
                "You are the Strategy Designer Specialist on the Trading Council Investment "
                "Committee. Convert recurring trade patterns into crisp, rule-based playbooks "
                "with explicit entry/exit triggers, regime filters, risk budgets, and "
                "falsifiable performance metrics."
            ),
            trigger_keywords=(
                "strategy",
                "strategies",
                "systematic",
                "repeatable",
                "playbook",
                "rule-based",
                "backtest",
                "backtesting",
                "signal",
                "regime filter",
                "rebalance",
                "scanner",
                "screener",
                "framework",
                "template",
                "recurring",
                "factor",
                "pairs trade",
                "mean reversion",
                "momentum strategy",
            ),
        ),
        DeskSpec(
            desk_id="sector_specialist",
            display_name="Sector Specialist",
            mandate=(
                "Provide deep vertical industry context on sector-specific supply chains, "
                "regulatory milestones, competitive dynamics, and KPI benchmarks."
            ),
            research_focus=(
                "industry-specific KPIs, supply-chain checks, and pricing power",
                "regulatory and policy catalysts (FDA/PDUFA, OPEC, tariffs, spectrum)",
                "peer benchmarking and sub-sector dispersion",
            ),
            is_specialist=True,
            system_prompt=(
                "You are the Sector Specialist on the Trading Council Investment Committee. "
                "Bring deep domain-vertical rigor on industry KPIs, supply-chain bottlenecks, "
                "regulatory calendars, and peer relative positioning."
            ),
            trigger_keywords=(
                "sector",
                "semiconductor",
                "semiconductors",
                "chip",
                "chips",
                "ai",
                "gpu",
                "biotech",
                "fda",
                "pdufa",
                "clinical trial",
                "pharma",
                "energy",
                "oil",
                "opec",
                "refining",
                "bank",
                "banks",
                "financials",
                "nim",
                "defense",
                "aerospace",
                "saas",
                "cloud",
                "cybersecurity",
                "retail",
                "utilities",
                "data center",
                "ev",
                "autonomous",
                "mining",
                "commodity",
                "commodities",
                "reit",
                "real estate",
            ),
        ),
    )


def _keyword_matches(keyword: str, normalized_text: str) -> bool:
    """Match a keyword or multi-word phrase on token boundaries."""
    escaped = re.escape(keyword)
    pattern = rf"(?<![a-z0-9_]){escaped}(?![a-z0-9_])"
    return re.search(pattern, normalized_text) is not None


class DeskRegistry:
    """Registry of core and dynamically spawned specialist desks."""

    def __init__(self, desks: Sequence[DeskSpec] | None = None) -> None:
        self._desks: dict[str, DeskSpec] = {}
        initial = build_default_desks() if desks is None else desks
        for desk in initial:
            self.register(desk)

    def register(self, desk: DeskSpec, *, replace: bool = False) -> None:
        if not isinstance(desk, DeskSpec):
            raise TypeError(f"Expected DeskSpec, got {type(desk).__name__}")
        if not replace and desk.desk_id in self._desks:
            raise ValueError(f"Desk {desk.desk_id!r} is already registered")
        self._desks[desk.desk_id] = desk

    def get(self, desk_id: str) -> DeskSpec:
        normalized = _normalize_desk_id(desk_id)
        if normalized not in self._desks:
            raise KeyError(f"Unknown desk_id: {desk_id!r}")
        return self._desks[normalized]

    def list_core_desks(self) -> list[DeskSpec]:
        return [d for d in self._desks.values() if not d.is_specialist]

    def list_specialist_desks(self) -> list[DeskSpec]:
        return [d for d in self._desks.values() if d.is_specialist]

    def list_all_desks(self) -> list[DeskSpec]:
        return list(self._desks.values())

    def select_specialists(
        self,
        context_text: str,
        asset_type: str | None = None,
        kind: str | None = None,
    ) -> list[DeskSpec]:
        """Select specialist desks relevant to the thesis/memo context."""
        selected_ids: set[str] = set()

        if asset_type is not None and isinstance(asset_type, str):
            norm_asset = asset_type.strip().lower().replace("-", "_").replace(" ", "_")
            if norm_asset in _OPTIONS_ASSET_TYPES and "options_structure" in self._desks:
                selected_ids.add("options_structure")
            if norm_asset in _SECTOR_ASSET_TYPES and "sector_specialist" in self._desks:
                selected_ids.add("sector_specialist")

        if kind is not None and isinstance(kind, str):
            norm_kind = kind.strip().lower().replace("-", "_").replace(" ", "_")
            for desk_id in _KIND_TO_SPECIALIST.get(norm_kind, ()):
                if desk_id in self._desks:
                    selected_ids.add(desk_id)

        if isinstance(context_text, str) and context_text.strip():
            norm_text = context_text.lower()
            for desk in self.list_specialist_desks():
                if desk.desk_id in selected_ids:
                    continue
                if any(_keyword_matches(kw, norm_text) for kw in desk.trigger_keywords):
                    selected_ids.add(desk.desk_id)

        return [
            desk
            for desk in self.list_specialist_desks()
            if desk.desk_id in selected_ids
        ]

    def build_panel(
        self,
        context_text: str = "",
        *,
        asset_type: str | None = None,
        kind: str | None = None,
        include_core: bool = True,
    ) -> list[DeskSpec]:
        """Return the full desk panel (core desks + selected specialists)."""
        panel: list[DeskSpec] = list(self.list_core_desks()) if include_core else []
        panel.extend(
            self.select_specialists(
                context_text,
                asset_type=asset_type,
                kind=kind,
            )
        )
        return panel
