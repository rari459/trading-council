"""Unit & integration tests for Trading Council v3 Slice 4B: InvestmentCommitteeEngine."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import pytest

from src.council_store import CouncilStore
from src.deliberation.ic_engine import (
    InvestmentCommitteeEngine,
    _memo_from_store_row,
    _merge_packets,
)
from src.deliberation.ic_models import MAX_VERSION_NUM
from src.deliberation.providers import CLIProviderRunner, ProviderCallResult
from src.desks.registry import DeskRegistry
from src.desks.router import ProviderPoolRouter
from src.research.toolkit import ResearchToolkit


# ------------------------------------------------------------------
# Deterministic mocks (zero network I/O, zero live CLI calls)
# ------------------------------------------------------------------


class MockResearchConnector:
    """Deterministic in-memory mock implementing ResearchConnectorProtocol."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_financials(
        self, symbol: str, period: str = "quarterly", limit: int = 4
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_financials", {"symbol": symbol, "period": period, "limit": limit}))
        return [
            {
                "period": "2026-Q3",
                "revenue": 35_000_000_000.0,
                "net_income": 18_000_000_000.0,
                "eps": 0.85,
                "free_cash_flow": 15_500_000_000.0,
                "total_debt": 8_500_000_000.0,
                "cash": 38_000_000_000.0,
            }
        ]

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]:
        self.calls.append(("get_equity_fundamentals", {"symbol": symbol}))
        return {
            "symbol": symbol,
            "market_cap": 3_100_000_000_000.0,
            "pe_ratio": 42.5,
            "debt_to_equity": 0.22,
            "sector": "Technology",
            "industry": "Semiconductors",
        }

    def get_sec_filing_index(
        self,
        symbol: str,
        form_types: str | Sequence[str] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_sec_filing_index", {"symbol": symbol, "limit": limit}))
        return [{"form_type": "10-Q", "filing_date": "2026-11-20", "accession": "0001-26-0001"}]

    def get_sec_filing_facts(
        self,
        symbol: str,
        filing_id: str | None = None,
        concept: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("get_sec_filing_facts", {"symbol": symbol}))
        return {"symbol": symbol, "facts": {"Revenues": 35_000_000_000.0}}

    def get_earnings_calendar(
        self,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_earnings_calendar", {"symbol": symbol}))
        return [{"symbol": symbol or "NVDA", "report_date": "2027-02-24"}]

    def get_earnings_results(self, symbol: str, limit: int = 4) -> list[dict[str, Any]]:
        self.calls.append(("get_earnings_results", {"symbol": symbol, "limit": limit}))
        return [
            {
                "quarter": "2026-Q3",
                "eps_actual": 0.85,
                "eps_estimate": 0.78,
                "surprise_pct": 8.97,
            }
        ]

    def get_equity_historicals(
        self, symbol: str, interval: str = "day", span: str = "3month"
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_equity_historicals", {"symbol": symbol, "interval": interval, "span": span}))
        return [
            {"close_price": 120.0, "high_price": 122.0, "low_price": 118.0},
            {"close_price": 126.5, "high_price": 128.0, "low_price": 124.0},
        ]

    def get_index_historicals(
        self, symbol: str, interval: str = "day", span: str = "3month"
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_index_historicals", {"symbol": symbol}))
        return [
            {"close_price": 560.0, "high_price": 565.0, "low_price": 555.0},
            {"close_price": 580.0, "high_price": 582.0, "low_price": 575.0},
        ]

    def get_equity_quotes(self, symbols: str | Sequence[str]) -> list[dict[str, Any]]:
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        self.calls.append(("get_equity_quotes", {"symbols": syms}))
        return [
            {"symbol": s, "last_trade_price": 126.5, "bid_price": 126.45, "ask_price": 126.55, "volume": 45_000_000}
            for s in syms
        ]

    def get_option_chains(
        self,
        symbol: str,
        expiration_date: str | None = None,
        option_type: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("get_option_chains", {"symbol": symbol}))
        return {
            "expiration_dates": ["2027-02-19", "2027-03-19"],
            "contracts": [
                {
                    "expiration_date": "2027-02-19",
                    "strike": 130.0,
                    "open_interest": 1450,
                    "implied_volatility": 0.44,
                    "bid": 4.20,
                    "ask": 4.35,
                }
            ],
        }

    def run_scan(
        self, criteria: dict[str, Any] | None = None, limit: int = 25
    ) -> list[dict[str, Any]]:
        self.calls.append(("run_scan", {"limit": limit}))
        return [{"symbol": "NVDA", "score": 94.0}, {"symbol": "MSFT", "score": 88.0}]

    def get_politician_trades(
        self, symbol: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        self.calls.append(("get_politician_trades", {"symbol": symbol, "limit": limit}))
        return [{"symbol": symbol or "NVDA", "transaction_type": "purchase", "transaction_date": "2026-12-10"}]


class ScriptedProviderRunner(CLIProviderRunner):
    """Test double for CLIProviderRunner dispatching by (provider, prompt)."""

    def __init__(
        self,
        handler: Callable[[str, str], tuple[bool, str, str | None]],
        *,
        providers: Sequence[str] = ("gemini", "codex", "claude"),
    ) -> None:
        super().__init__(providers=providers)
        self._handler = handler
        self.invocations: list[tuple[str, str]] = []

    def invoke(
        self,
        provider: str,
        prompt: str,
        *,
        parser: Callable[[str], Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        self.invocations.append((provider, prompt))
        ok, raw_output, error = self._handler(provider, prompt)
        if not ok:
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output=raw_output,
                error=error or f"{provider} failed",
                duration_ms=12.5,
            )
        if parser is not None:
            try:
                parsed = parser(raw_output)
            except Exception as exc:
                return ProviderCallResult(
                    agent_name=provider,
                    ok=False,
                    parsed_payload=None,
                    raw_output=raw_output,
                    error=f"parse error: {exc}",
                    duration_ms=12.5,
                )
        else:
            parsed = raw_output
        return ProviderCallResult(
            agent_name=provider,
            ok=True,
            parsed_payload=parsed,
            raw_output=raw_output,
            error=None,
            duration_ms=15.0,
        )


def _extract_desk_from_prompt(prompt: str) -> str:
    marker = "[ISOLATED DESK SESSION: "
    idx = prompt.find(marker)
    assert idx != -1, f"Missing isolated desk header in prompt: {prompt[:120]}"
    rest = prompt[idx + len(marker) :]
    return rest.split(" |", 1)[0].strip()


def _make_memo_json(
    *,
    desk_id: str,
    version_num: int = 1,
    memo_kind: str = "trade_pick",
    title: str = "NVDA Breakout Long",
    symbol: str | None = "NVDA",
    asset_type: str = "stock",
    thesis: str = "Strong revenue acceleration with breakout above 125.",
    changes_summary: str | None = None,
) -> str:
    if memo_kind == "trade_pick":
        trade_params: dict[str, Any] = {
            "action": "buy",
            "asset_type": asset_type,
            "entry_price": 126.5,
            "stop_price": 119.0,
            "target_price": 145.0,
            "quantity": 10,
            "risk_usd": 75.0,
        }
    else:
        trade_params = {
            "rules": ["Enter on 20-day breakout with RS > 1.05"],
            "universe": ["NVDA", "MSFT"],
            "entry_signal": "Close above 20d high on 1.5x volume",
            "exit_signal": "ATR trailing stop 2.0x",
            "risk_budget_usd": 120.0,
        }
    payload: dict[str, Any] = {
        "memo_kind": memo_kind,
        "version_num": version_num,
        "desk_id": desk_id,
        "title": title,
        "symbol": symbol,
        "thesis": thesis,
        "evidence": ["Q3 revenue $35B", "EPS beat +8.97%"],
        "trade_params": trade_params,
        "bear_case": "Valuation compression if hyperscaler capex slows.",
        "citations": [
            {"tool": "get_financials", "symbol": symbol or "NVDA", "summary": "Q3 rev $35B"}
        ],
    }
    if changes_summary is not None:
        payload["changes_summary"] = changes_summary
    return json.dumps(payload)


def _make_reply_json(
    *,
    desk_id: str,
    verdict: str,
    confidence: float = 0.8,
    rationale: str = "Independent review completed.",
    gaps: list[str] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "desk_id": desk_id,
        "verdict": verdict,
        "confidence": confidence,
        "rationale": rationale,
        "gaps": gaps or [],
        "citations": [
            {"source": "robinhood_mcp", "ref": "get_equity_fundamentals:NVDA", "claim": "P/E 42.5"}
        ],
    }
    return json.dumps(payload)


def _make_store() -> CouncilStore:
    store = CouncilStore(":memory:")
    store.init_schema()
    return store


def _fixed_clock() -> datetime:
    return datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------
# Test 1: Full OPEN -> REVISE -> Memo v2 -> APPROVE lifecycle
# ------------------------------------------------------------------


def test_full_lifecycle_open_revise_v2_consensus_approved() -> None:
    store = _make_store()
    # Seed prior IC memory so Stage 1 queries and embeds it.
    store.save_ic_memory(
        outcome="LESSON",
        summary="Always verify debt maturity before sizing above $100 risk.",
        symbol="NVDA",
        lessons=["Check balance sheet leverage"],
        tags=["sizing"],
    )

    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    seen_prompts: list[str] = []

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        seen_prompts.append(prompt)
        desk_id = _extract_desk_from_prompt(prompt)

        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="MSFT Enterprise Margin Expansion",
                    symbol="MSFT",
                    thesis="Steady enterprise margin expansion with strong cash flow.",
                ),
                None,
            )

        if "IC Memo Revision (v2)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=2,
                    title="MSFT Enterprise Margin Expansion",
                    symbol="MSFT",
                    thesis="Tightened stop to 121.0 and verified Q3 balance sheet cash buffer.",
                    changes_summary="Verified debt-to-equity (0.22) and tightened stop loss.",
                ),
                None,
            )

        if "Adversarial Red-Team Review" in prompt:
            # Round 1 (v1): peers request REVISE with explicit gap
            if '"version_num": 1' in prompt:
                if desk_id == "risk_red_team":
                    return (
                        True,
                        _make_reply_json(
                            desk_id=desk_id,
                            verdict="REVISE",
                            confidence=0.72,
                            rationale="Need balance sheet debt check and tighter stop.",
                            gaps=["Verify balance sheet debt and tighten stop level"],
                        ),
                        None,
                    )
                if desk_id == "quant_technicals":
                    return (
                        True,
                        _make_reply_json(
                            desk_id=desk_id,
                            verdict="REVISE",
                            confidence=0.70,
                            rationale="Confirm technical support level.",
                            gaps=["Confirm 3-month technical support level"],
                        ),
                        None,
                    )
                return (
                    True,
                    _make_reply_json(
                        desk_id=desk_id,
                        verdict="APPROVE",
                        confidence=0.80,
                        rationale="Macro backdrop supportive.",
                    ),
                    None,
                )
            # Round 2 (v2): peers APPROVE
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="APPROVE",
                    confidence=0.88,
                    rationale="Memo v2 resolves all open gaps cleanly.",
                ),
                None,
            )

        raise AssertionError(f"Unexpected prompt for {desk_id}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    snapshot = {"equity": 5000.0, "positions": [{"symbol": "MSFT", "qty": 5}]}
    orig = engine.run_origination(
        snapshot,
        desks=["fundamental_balance_sheet"],
        run_date="2026-12-30",
        seed="test-lifecycle",
    )
    assert orig.ic_memory_count == 1
    assert len(orig.threads) == 1
    assert len(orig.failed_desks) == 0

    thread_id = orig.threads[0].thread_id
    # Origination prompt included seeded IC memory
    assert "Always verify debt maturity" in seen_prompts[0]

    # Verify OPEN state after Stage 1
    detail_after_orig = store.get_thread_detail(thread_id)
    assert detail_after_orig is not None
    assert detail_after_orig["status"] == "OPEN"
    assert len(detail_after_orig["revisions"]) == 1
    assert detail_after_orig["revisions"][0]["version_num"] == 1
    assert len(detail_after_orig["citations"]) > 0
    assert len(detail_after_orig["desk_runs"]) == 1

    # Run Stage 2 + Stage 3 revision loop
    rounds = engine.run_revision_loop(
        thread_id,
        run_date="2026-12-30",
        seed="test-lifecycle",
    )
    assert len(rounds) == 2
    assert rounds[0].round_num == 1
    assert rounds[0].evaluation.next_status == "IN_REVISION"
    assert rounds[1].round_num == 2
    assert rounds[1].evaluation.next_status == "CONSENSUS_APPROVED"

    # Verify full SQLite persistence
    final = store.get_thread_detail(thread_id)
    assert final is not None
    assert final["status"] == "CONSENSUS_APPROVED"
    assert final["current_round"] == 2
    assert [r["version_num"] for r in final["revisions"]] == [1, 2]
    assert final["latest_revision_id"] == final["revisions"][1]["revision_id"]
    assert final["revisions"][1]["changes_summary"] is not None

    round1_replies = [r for r in final["replies"] if r["round_num"] == 1]
    round2_replies = [r for r in final["replies"] if r["round_num"] == 2]
    assert len(round1_replies) == 3  # 3 core peers (excluding fundamental_balance_sheet)
    assert len(round2_replies) == 3
    assert all(r["verdict"] == "APPROVE" for r in round2_replies)
    assert all(r["desk_id"] != "fundamental_balance_sheet" for r in final["replies"])

    # Citations persisted for both revisions and replies
    assert any(c["revision_id"] == final["revisions"][0]["revision_id"] for c in final["citations"])
    assert any(c["revision_id"] == final["revisions"][1]["revision_id"] for c in final["citations"])
    assert any(c["reply_id"] is not None for c in final["citations"])

    # Desk runs: 1 origination + 3 round-1 peers + 1 v2 revision + 3 round-2 peers = 8
    assert len(final["desk_runs"]) == 8

    # Approved thread should NOT record a KILLED memory entry
    killed_mem = store.query_ic_memory(outcome="KILLED", thread_id=thread_id)
    assert killed_mem == []


# ------------------------------------------------------------------
# Test 2: REJECT majority -> KILLED + ic_memory entry
# ------------------------------------------------------------------


def test_reject_majority_kills_thread_and_records_ic_memory() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="Overextended Momentum Chase",
                    symbol="AMD",
                    thesis="Chasing extended rally.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            verdict = "REJECT" if desk_id in ("risk_red_team", "fundamental_balance_sheet") else "APPROVE"
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict=verdict,
                    confidence=0.9,
                    rationale="Poor risk/reward and stretched valuation.",
                ),
                None,
            )
        raise AssertionError(f"Unexpected prompt: {prompt[:100]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    cycle = engine.run_full_ic_cycle(
        {"equity": 5000.0},
        symbols=["AMD"],
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="test-reject",
    )
    assert len(cycle.killed_thread_ids) == 1
    assert cycle.approved_thread_ids == ()

    tid = cycle.killed_thread_ids[0]
    rounds = cycle.rounds_by_thread[tid]
    assert len(rounds) == 1
    assert rounds[0].evaluation.next_status == "KILLED"
    assert rounds[0].evaluation.rejects == 2
    assert rounds[0].memory_id is not None

    detail = store.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "KILLED"
    assert detail["current_round"] == 1

    memories = store.query_ic_memory(outcome="KILLED", thread_id=tid)
    assert len(memories) == 1
    assert memories[0]["symbol"] == "AMD"
    assert "REJECT majority" in memories[0]["summary"]


# ------------------------------------------------------------------
# Test 3: Max-3-round exhaustion -> KILLED + ic_memory entry
# ------------------------------------------------------------------


def test_max_rounds_exhaustion_kills_thread_and_records_ic_memory() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="Unresolved Margin Thesis",
                    symbol="AAPL",
                    thesis="Services margin expansion thesis.",
                ),
                None,
            )
        if "IC Memo Revision (v2)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=2,
                    title="Unresolved Margin Thesis",
                    symbol="AAPL",
                    thesis="Revised v2 with partial data.",
                    changes_summary="Added partial Q3 margin breakdown.",
                ),
                None,
            )
        if "IC Memo Revision (v3)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=3,
                    title="Unresolved Margin Thesis",
                    symbol="AAPL",
                    thesis="Final v3 revision.",
                    changes_summary="Attempted to resolve remaining gaps.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="REVISE",
                    confidence=0.75,
                    rationale="Evidence still insufficient.",
                    gaps=["Provide quantified China demand sensitivity"],
                ),
                None,
            )
        raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    cycle = engine.run_full_ic_cycle(
        {"equity": 5000.0},
        symbols=["AAPL"],
        desks=["fundamental_balance_sheet"],
        run_date="2026-12-30",
        seed="test-exhaustion",
    )
    assert len(cycle.killed_thread_ids) == 1
    tid = cycle.killed_thread_ids[0]
    rounds = cycle.rounds_by_thread[tid]
    assert len(rounds) == 3
    assert [r.evaluation.next_status for r in rounds] == [
        "IN_REVISION",
        "IN_REVISION",
        "KILLED",
    ]

    detail = store.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "KILLED"
    assert detail["current_round"] == 3
    assert [r["version_num"] for r in detail["revisions"]] == [1, 2, 3]

    memories = store.query_ic_memory(outcome="KILLED", thread_id=tid)
    assert len(memories) == 1
    assert memories[0]["symbol"] == "AAPL"
    assert "max 3 rounds exhausted" in memories[0]["summary"]


# ------------------------------------------------------------------
# Test 4: Dynamic specialist desk spawning (options & strategy)
# ------------------------------------------------------------------


def test_dynamic_specialist_spawning_options_structure() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="NVDA 45-DTE Call Debit Spread",
                    symbol="NVDA",
                    asset_type="debit_spread",
                    thesis="Defined-risk 45 DTE call debit spread capturing IV skew.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="APPROVE",
                    confidence=0.85,
                    rationale="Options liquidity OI >= 100 and spread < 10% verified.",
                ),
                None,
            )
        raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    orig = engine.run_origination(
        {"equity": 5000.0},
        symbols=["NVDA"],
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="test-options",
    )
    assert len(orig.threads) == 1
    assert "options_structure" in orig.threads[0].specialist_desks

    tid = orig.threads[0].thread_id
    round_res = engine.run_red_team_round(tid, run_date="2026-12-30", seed="test-options")
    assert "options_structure" in round_res.peer_desks
    assert any(r.desk_id == "options_structure" for r in round_res.replies)
    assert round_res.evaluation.next_status == "CONSENSUS_APPROVED"

    # Verify options_structure pulled option chains via ResearchToolkit
    called_tools = [name for name, _ in connector.calls]
    assert "get_option_chains" in called_tools

    detail = store.get_thread_detail(tid)
    assert detail is not None
    reply_desks = {r["desk_id"] for r in detail["replies"]}
    assert "options_structure" in reply_desks


def test_dynamic_specialist_spawning_strategy_designer() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    memo_kind="strategy",
                    title="Systematic Momentum Playbook",
                    symbol=None,
                    thesis="Repeatable systematic momentum strategy with regime filter.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="APPROVE",
                    confidence=0.82,
                    rationale="Rules and risk budget are well-defined.",
                ),
                None,
            )
        raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    orig = engine.run_origination(
        {"equity": 5000.0},
        symbols=["NVDA"],
        desks=["macro_catalyst"],
        run_date="2026-12-30",
        seed="test-strategy",
    )
    assert "strategy_designer" in orig.threads[0].specialist_desks
    round_res = engine.run_red_team_round(
        orig.threads[0].thread_id, run_date="2026-12-30", seed="test-strategy"
    )
    assert "strategy_designer" in round_res.peer_desks
    assert round_res.evaluation.next_status == "CONSENSUS_APPROVED"


# ------------------------------------------------------------------
# Test 5: Provider failover during a round (same-provider subagent)
# ------------------------------------------------------------------


def test_provider_failover_during_round_recorded_in_desk_runs() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="MSFT Quality Compounder",
                    symbol="MSFT",
                    thesis="Durable cash flow growth.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            # Simulate codex hitting quota exhaustion during peer red-team round
            if provider == "codex":
                return (False, "", "insufficient_quota: codex credit balance exhausted")
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="APPROVE",
                    confidence=0.84,
                    rationale="Verified fundamentals and risk parameters.",
                ),
                None,
            )
        raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    orig = engine.run_origination(
        {"equity": 5000.0},
        symbols=["MSFT"],
        desks=["fundamental_balance_sheet"],
        run_date="2026-12-30",
        seed="test-failover",
    )
    tid = orig.threads[0].thread_id

    round_res = engine.run_red_team_round(
        tid,
        run_date="2026-12-30",
        seed="test-failover",
    )
    assert round_res.evaluation.next_status == "CONSENSUS_APPROVED"
    assert len(round_res.replies) == 3

    # Check persisted desk_runs in SQLite for failover & same-provider subagent metadata
    detail = store.get_thread_detail(tid)
    assert detail is not None
    peer_runs = [
        dr for dr in detail["desk_runs"] if dr["logical_desk"] != "fundamental_balance_sheet"
    ]
    assert len(peer_runs) == 3
    failover_runs = [dr for dr in peer_runs if dr["failover_from"] == "codex"]
    assert len(failover_runs) >= 1
    assert failover_runs[0]["is_same_provider_subagent"] is True
    assert failover_runs[0]["physical_provider"] in ("gemini", "claude")
    assert "quota" in (failover_runs[0]["failover_reason"] or "").lower()
    assert not router.is_healthy("codex")


# ------------------------------------------------------------------
# Test 6: Revision failure fail-closed + validation + domain isolation
# ------------------------------------------------------------------


def test_revision_failure_kills_thread_fail_closed() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        desk_id = _extract_desk_from_prompt(prompt)
        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    title="Fragile Thesis",
                    symbol="TSLA",
                    thesis="Initial thesis.",
                ),
                None,
            )
        if "Adversarial Red-Team Review" in prompt:
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="REVISE",
                    confidence=0.7,
                    rationale="Missing stop justification.",
                    gaps=["Justify stop placement"],
                ),
                None,
            )
        if "IC Memo Revision (v2)" in prompt:
            return (False, "", "timeout waiting for provider")
        raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    cycle = engine.run_full_ic_cycle(
        {"equity": 5000.0},
        symbols=["TSLA"],
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="test-rev-fail",
    )
    assert len(cycle.killed_thread_ids) == 1
    tid = cycle.killed_thread_ids[0]
    detail = store.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "KILLED"
    memories = store.query_ic_memory(outcome="KILLED", thread_id=tid)
    assert len(memories) == 1


def test_engine_validation_and_domain_isolation() -> None:
    store = _make_store()
    toolkit = ResearchToolkit(MockResearchConnector(), clock=_fixed_clock)
    registry = DeskRegistry()
    router = ProviderPoolRouter(registry=registry)

    for bad_rounds in (0, -1, 4, True):
        with pytest.raises(ValueError, match="max_rounds"):
            InvestmentCommitteeEngine(
                desk_registry=registry,
                router=router,
                research_toolkit=toolkit,
                store=store,
                max_rounds=bad_rounds,  # type: ignore[arg-type]
            )

    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )
    with pytest.raises(KeyError, match="Unknown research thread_id"):
        engine.run_red_team_round("nonexistent-thread")

    # Domain isolation: zero `neuros` imports in src/deliberation/ic_engine.py
    ic_engine_path = Path(__file__).resolve().parents[1] / "src" / "deliberation" / "ic_engine.py"
    tree = ast.parse(ic_engine_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("neuros"), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("neuros"), f"Forbidden import: {node.module}"


# ------------------------------------------------------------------
# Test 7: NEU-208 hardening edge cases
# ------------------------------------------------------------------


def test_memo_from_store_row_excludes_peer_reply_citations() -> None:
    store = _make_store()
    tid = store.create_thread(
        title="NVDA Momentum Long",
        originating_desk="quant_technicals",
        memo_kind="trade_pick",
        symbol="NVDA",
        status="OPEN",
        current_round=1,
    )
    rev_id = store.save_memo_revision(
        tid,
        version_num=1,
        desk_id="quant_technicals",
        thesis="Breakout above 125.",
        memo_kind="trade_pick",
        evidence=["Strong volume"],
        trade_params={
            "action": "buy",
            "asset_type": "stock",
            "entry_price": 126.5,
            "stop_price": 119.0,
            "target_price": 145.0,
            "quantity": 10,
            "risk_usd": 75.0,
        },
        bear_case="Multiple compression.",
        update_thread=True,
    )
    # Persist one memo-level citation (reply_id=None)
    store.save_research_citation(
        tid,
        "get_equity_historicals",
        revision_id=rev_id,
        reply_id=None,
        symbol="NVDA",
        summary="3m trend up",
    )
    # Persist a peer red-team reply and counter-citation with both revision_id and reply_id
    reply_id = store.save_thread_reply(
        tid,
        1,
        "risk_red_team",
        "REVISE",
        revision_id=rev_id,
        confidence=0.75,
        rationale="Check drawdown risk.",
        gaps=["Verify stop"],
    )
    store.save_research_citation(
        tid,
        "get_equity_fundamentals",
        revision_id=rev_id,
        reply_id=reply_id,
        symbol="NVDA",
        summary="Peer counter-citation P/E 42.5",
    )

    detail = store.get_thread_detail(tid)
    assert detail is not None
    reconstructed = _memo_from_store_row(detail, detail["revisions"][-1], detail["citations"])
    assert len(reconstructed.citations) == 1
    assert reconstructed.citations[0]["tool"] == "get_equity_historicals"
    assert reconstructed.citations[0]["summary"] == "3m trend up"


def test_persist_citations_deduplicates_overlapping_packet_citations() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()
    router = ProviderPoolRouter(registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    tid = store.create_thread(
        title="NVDA Call Spread",
        originating_desk="quant_technicals",
        memo_kind="trade_pick",
        symbol="NVDA",
        status="OPEN",
        current_round=1,
    )
    rev_id = store.save_memo_revision(
        tid,
        version_num=1,
        desk_id="quant_technicals",
        thesis="Options setup.",
        memo_kind="trade_pick",
        evidence=["IV reasonable"],
        trade_params={
            "action": "buy",
            "asset_type": "option",
            "entry_price": 4.3,
            "stop_price": 2.1,
            "target_price": 7.5,
            "quantity": 1,
            "risk_usd": 220.0,
        },
        bear_case="Theta decay.",
        update_thread=True,
    )

    # Simulate options_structure merged packet: technicals + options both fetch get_equity_quotes
    tech_packet = toolkit.gather_red_team_packet("NVDA", focus="technicals")
    opt_packet = toolkit.gather_options_packet("NVDA")
    merged = _merge_packets(tech_packet, opt_packet)

    raw_quote_cits = [c for c in merged.citations if c.tool == "get_equity_quotes"]
    assert len(raw_quote_cits) >= 2, "Expected overlapping get_equity_quotes citations in merged packet"

    saved_count = engine._persist_citations(
        thread_id=tid,
        packet_citations=merged.citations,
        declared_citations=[],
        revision_id=rev_id,
        fallback_symbol="NVDA",
    )

    detail = store.get_thread_detail(tid)
    assert detail is not None
    persisted = detail["citations"]
    assert saved_count == len(persisted)
    assert saved_count < len(merged.citations)

    persisted_keys = [(c["tool"], c["symbol"] or "", c["summary"] or "") for c in persisted]
    assert len(persisted_keys) == len(set(persisted_keys))
    assert sum(1 for c in persisted if c["tool"] == "get_equity_quotes") == 1


def test_run_red_team_round_respects_explicit_revision_id_when_memo_none() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    seen_prompts: list[str] = []

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        seen_prompts.append(prompt)
        desk_id = _extract_desk_from_prompt(prompt)
        return (
            True,
            _make_reply_json(
                desk_id=desk_id,
                verdict="APPROVE",
                confidence=0.85,
                rationale="Reviewed targeted revision.",
            ),
            None,
        )

    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    tid = store.create_thread(
        title="NVDA Multi-Revision Thread",
        originating_desk="fundamental_balance_sheet",
        memo_kind="trade_pick",
        symbol="NVDA",
        status="IN_REVISION",
        current_round=2,
    )
    rev1_id = store.save_memo_revision(
        tid,
        version_num=1,
        desk_id="fundamental_balance_sheet",
        thesis="UNIQUE_THESIS_V1_MARKER",
        memo_kind="trade_pick",
        evidence=["v1 evidence"],
        trade_params={
            "action": "buy",
            "asset_type": "stock",
            "entry_price": 120.0,
            "stop_price": 114.0,
            "target_price": 135.0,
            "quantity": 10,
            "risk_usd": 60.0,
        },
        bear_case="v1 bear case.",
        update_thread=True,
    )
    rev2_id = store.save_memo_revision(
        tid,
        version_num=2,
        desk_id="fundamental_balance_sheet",
        thesis="UNIQUE_THESIS_V2_MARKER",
        memo_kind="trade_pick",
        evidence=["v2 evidence"],
        trade_params={
            "action": "buy",
            "asset_type": "stock",
            "entry_price": 125.0,
            "stop_price": 118.0,
            "target_price": 142.0,
            "quantity": 10,
            "risk_usd": 70.0,
        },
        bear_case="v2 bear case.",
        changes_summary="Updated to v2.",
        update_thread=True,
    )
    assert rev1_id != rev2_id

    # Explicit older revision_id with memo=None must reconstruct v1, not v2.
    round_res = engine.run_red_team_round(
        tid,
        round_num=1,
        revision_id=rev1_id,
        peer_desks=["risk_red_team"],
        run_date="2026-12-30",
        seed="test-explicit-rev",
    )
    assert round_res.revision_id == rev1_id
    assert len(seen_prompts) == 1
    assert "UNIQUE_THESIS_V1_MARKER" in seen_prompts[0]
    assert "UNIQUE_THESIS_V2_MARKER" not in seen_prompts[0]

    # Unknown explicit revision_id must fail fast with KeyError.
    with pytest.raises(KeyError, match="Unknown revision_id"):
        engine.run_red_team_round(
            tid,
            revision_id="nonexistent-revision-id",
            peer_desks=["risk_red_team"],
        )


def test_run_revision_loop_fails_closed_at_max_version_num() -> None:
    store = _make_store()
    connector = MockResearchConnector()
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    def unexpected_handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        raise AssertionError(f"Router should not be invoked when version_num >= MAX_VERSION_NUM: {prompt[:80]}")

    runner = ScriptedProviderRunner(unexpected_handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    tid = store.create_thread(
        title="Already At Max Version",
        originating_desk="quant_technicals",
        memo_kind="trade_pick",
        symbol="NVDA",
        status="IN_REVISION",
        current_round=1,
    )
    store.save_memo_revision(
        tid,
        version_num=MAX_VERSION_NUM,
        desk_id="quant_technicals",
        thesis="Already at v3.",
        memo_kind="trade_pick",
        evidence=["v3 evidence"],
        trade_params={
            "action": "buy",
            "asset_type": "stock",
            "entry_price": 126.5,
            "stop_price": 119.0,
            "target_price": 145.0,
            "quantity": 10,
            "risk_usd": 75.0,
        },
        bear_case="v3 bear case.",
        changes_summary="Already v3.",
        update_thread=True,
    )

    rounds = engine.run_revision_loop(
        tid,
        run_date="2026-12-30",
        seed="test-max-ver",
    )
    assert rounds == []
    assert runner.invocations == []

    detail = store.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "KILLED"
    assert len(detail["revisions"]) == 1

    memories = store.query_ic_memory(outcome="KILLED", thread_id=tid)
    assert len(memories) == 1
    assert f"v{MAX_VERSION_NUM}" in memories[0]["summary"]
