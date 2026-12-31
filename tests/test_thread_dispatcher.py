"""Unit & integration tests for Trading Council v3.1 Slice 4: ThreadEventDispatcher."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

import pytest

from src.connectors.robinhood_mcp import RobinhoodMCPConnector
from src.council_store import CouncilStore
from src.deliberation.ic_engine import InvestmentCommitteeEngine
from src.deliberation.ic_models import InvestmentMemo, RedTeamReply
from src.deliberation.providers import CLIProviderRunner, ProviderCallResult
from src.deliberation.thread_dispatcher import (
    DispatchBatchResult,
    ThreadEventDispatcher,
    US_EASTERN_TZ,
    is_us_equity_market_open,
)
from src.desks.registry import DeskRegistry
from src.desks.router import ProviderPoolRouter
from src.execution.auto_executor import AutoExecutionPipeline
from src.policy import AccountState
from src.research.toolkit import ResearchToolkit


# ------------------------------------------------------------------
# Deterministic test doubles (zero network I/O, zero live broker calls)
# ------------------------------------------------------------------


class MockResearchConnector:
    """Minimal in-memory mock implementing ResearchConnectorProtocol."""

    def get_financials(self, symbol: str, period: str = "quarterly", limit: int = 4) -> list[dict[str, Any]]:
        return [{"period": "2026-Q3", "revenue": 35_000_000_000.0, "eps": 0.85, "free_cash_flow": 15_000_000_000.0}]

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol, "market_cap": 3_100_000_000_000.0, "pe_ratio": 42.5, "debt_to_equity": 0.22}

    def get_sec_filing_index(self, symbol: str, form_types: str | Sequence[str] | None = None, limit: int = 10) -> list[dict[str, Any]]:
        return [{"form_type": "10-Q", "filing_date": "2026-11-20", "accession": "0001-26-0001"}]

    def get_sec_filing_facts(self, symbol: str, filing_id: str | None = None, concept: str | None = None) -> dict[str, Any]:
        return {"symbol": symbol, "facts": {"Revenues": 35_000_000_000.0}}

    def get_earnings_calendar(self, symbol: str | None = None, start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
        return [{"symbol": symbol or "NVDA", "report_date": "2027-02-24"}]

    def get_earnings_results(self, symbol: str, limit: int = 4) -> list[dict[str, Any]]:
        return [{"quarter": "2026-Q3", "eps_actual": 0.85, "eps_estimate": 0.78}]

    def get_equity_historicals(self, symbol: str, interval: str = "day", span: str = "3month") -> list[dict[str, Any]]:
        return [{"close_price": 120.0}, {"close_price": 126.5}]

    def get_index_historicals(self, symbol: str, interval: str = "day", span: str = "3month") -> list[dict[str, Any]]:
        return [{"close_price": 560.0}, {"close_price": 580.0}]

    def get_equity_quotes(self, symbols: str | Sequence[str]) -> list[dict[str, Any]]:
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        return [{"symbol": s, "last_trade_price": 126.5, "bid_price": 126.45, "ask_price": 126.55} for s in syms]

    def get_option_chains(self, symbol: str, expiration_date: str | None = None, option_type: str | None = None) -> dict[str, Any]:
        return {"expiration_dates": ["2027-02-19"], "contracts": []}

    def run_scan(self, criteria: dict[str, Any] | None = None, limit: int = 25) -> list[dict[str, Any]]:
        return [{"symbol": "NVDA", "score": 94.0}]

    def get_politician_trades(self, symbol: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return []


class ScriptedProviderRunner(CLIProviderRunner):
    """Deterministic CLIProviderRunner double recording every LLM invocation."""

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
                error=error or "scripted failure",
                duration_ms=10.0,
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
                    duration_ms=10.0,
                )
        else:
            parsed = raw_output
        return ProviderCallResult(
            agent_name=provider,
            ok=True,
            parsed_payload=parsed,
            raw_output=raw_output,
            error=None,
            duration_ms=10.0,
        )


class MockMCPTransport:
    """In-memory JSON-RPC transport double for RobinhoodMCPConnector."""

    def __init__(self, *, agentic_allowed: bool = True) -> None:
        self.agentic_allowed = agentic_allowed
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        self.tool_calls.append((name, args))
        if name == "get_account":
            return {
                "nickname": "MCP",
                "equity": 1000.0,
                "buying_power": 1000.0,
                "agentic_allowed": self.agentic_allowed,
            }
        if name in ("get_open_orders", "get_recent_orders"):
            return {"orders": []}
        if name == "review_equity_order":
            return {"status": "reviewed", "order_preview_id": "rev-001", "arguments": args}
        if name == "place_equity_order":
            return {"status": "placed", "order_id": "ord-001", "arguments": args}
        return {}


def _make_store() -> CouncilStore:
    store = CouncilStore("sqlite:///:memory:")
    store.init_schema()
    return store


def _make_trade_pick_params(symbol: str = "NVDA") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "action": "buy",
        "asset_type": "stock",
        "quantity": 1,
        "order_type": "limit",
        "limit_price": 120.0,
        "entry_price": 120.0,
        "stop_price": 100.0,
        "target_price": 150.0,
        "notional_usd": 120.0,
        "risk_usd": 20.0,
        "sleeve": "active",
        "time_in_force": "gfd",
    }


def _seed_open_thread(
    store: CouncilStore,
    *,
    originating_desk: str = "fundamental_balance_sheet",
    peer_desks: Sequence[str] = ("macro_catalyst", "quant_technicals", "risk_red_team"),
    symbol: str = "NVDA",
    current_round: int = 1,
    version_num: int = 1,
    status: str = "OPEN",
) -> tuple[str, str]:
    thread_id = store.create_thread(
        title=f"Long {symbol} breakout",
        originating_desk=originating_desk,
        symbol=symbol,
        memo_kind="trade_pick",
        status=status,
        current_round=current_round,
    )
    revision_id = store.save_memo_revision(
        thread_id,
        version_num=version_num,
        desk_id=originating_desk,
        thesis=f"{symbol} secular growth with strong balance sheet.",
        memo_kind="trade_pick",
        evidence=["P/E 42.5x", "FCF $15.5B"],
        trade_params=_make_trade_pick_params(symbol),
        bear_case="Multiple compression if hyperscaler capex slows.",
        changes_summary=(f"Revised to v{version_num}." if version_num > 1 else None),
        update_thread=True,
    )
    subs = [(originating_desk, "author")] + [(d, "peer") for d in peer_desks]
    store.subscribe_desks_to_thread(thread_id, subs)
    return thread_id, revision_id


def _reply_json(desk_id: str, verdict: str, *, gaps: Sequence[str] = ()) -> str:
    return json.dumps(
        {
            "desk_id": desk_id,
            "verdict": verdict,
            "confidence": 0.85,
            "rationale": f"{desk_id} verdict is {verdict}.",
            "gaps": list(gaps),
            "citations": [
                {
                    "source": "robinhood_mcp",
                    "ref": "get_equity_fundamentals:NVDA",
                    "claim": "Verified fundamentals snapshot.",
                }
            ],
        }
    )


def _revision_memo_json(
    desk_id: str,
    version_num: int,
    *,
    symbol: str = "NVDA",
    changes_summary: str = "Addressed peer & CIO gaps.",
) -> str:
    return json.dumps(
        {
            "desk_id": desk_id,
            "memo_kind": "trade_pick",
            "title": f"Long {symbol} breakout v{version_num}",
            "symbol": symbol,
            "version_num": version_num,
            "thesis": f"Updated v{version_num} thesis for {symbol} with tightened risk.",
            "evidence": ["P/E 42.5x", "Revised stop-loss and margin buffer"],
            "trade_params": _make_trade_pick_params(symbol),
            "bear_case": "Rate shock and capex slowdown.",
            "changes_summary": changes_summary,
            "citations": [
                {
                    "source": "robinhood_mcp",
                    "ref": f"get_financials:{symbol}",
                    "claim": "Confirmed FCF coverage.",
                }
            ],
        }
    )


def _build_engine(
    store: CouncilStore,
    handler: Callable[[str, str], tuple[bool, str, str | None]],
    *,
    max_rounds: int = 3,
) -> tuple[InvestmentCommitteeEngine, ScriptedProviderRunner]:
    registry = DeskRegistry()
    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    toolkit = ResearchToolkit(connector=MockResearchConnector())
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=max_rounds,
    )
    return engine, runner


# ------------------------------------------------------------------
# 1. Market-Hours Guard Helper Tests
# ------------------------------------------------------------------


class TestMarketHoursGuard:
    def test_open_during_regular_weekday_hours_et(self) -> None:
        # Wednesday 09:30 ET (exact open), 12:00 ET, 15:59:59 ET
        assert is_us_equity_market_open(datetime(2026, 4, 15, 9, 30, 0, tzinfo=US_EASTERN_TZ)) is True
        assert is_us_equity_market_open(datetime(2026, 4, 15, 12, 0, 0, tzinfo=US_EASTERN_TZ)) is True
        assert is_us_equity_market_open(datetime(2026, 4, 15, 15, 59, 59, tzinfo=US_EASTERN_TZ)) is True

    def test_closed_before_open_and_at_or_after_close(self) -> None:
        # Wednesday 09:29:59 ET, 16:00:00 ET (exclusive), 18:00 ET
        assert is_us_equity_market_open(datetime(2026, 4, 15, 9, 29, 59, tzinfo=US_EASTERN_TZ)) is False
        assert is_us_equity_market_open(datetime(2026, 4, 15, 16, 0, 0, tzinfo=US_EASTERN_TZ)) is False
        assert is_us_equity_market_open(datetime(2026, 4, 15, 18, 0, 0, tzinfo=US_EASTERN_TZ)) is False

    def test_closed_on_weekends(self) -> None:
        # Saturday & Sunday at noon ET
        assert is_us_equity_market_open(datetime(2026, 4, 18, 12, 0, 0, tzinfo=US_EASTERN_TZ)) is False
        assert is_us_equity_market_open(datetime(2026, 4, 19, 12, 0, 0, tzinfo=US_EASTERN_TZ)) is False

    def test_converts_utc_and_naive_datetimes(self) -> None:
        # Jan 14, 2026 is EST (UTC-5): 14:30 UTC == 09:30 EST (open), 14:00 UTC == 09:00 EST (closed)
        assert is_us_equity_market_open(datetime(2026, 1, 14, 14, 30, 0, tzinfo=timezone.utc)) is True
        assert is_us_equity_market_open(datetime(2026, 1, 14, 14, 0, 0, tzinfo=timezone.utc)) is False
        # Naive datetime treated as UTC
        assert is_us_equity_market_open(datetime(2026, 1, 14, 15, 0, 0)) is True
        # Pacific time: 06:30 PT == 09:30 ET (open)
        la_tz = ZoneInfo("America/Los_Angeles")
        assert is_us_equity_market_open(datetime(2026, 4, 15, 6, 30, 0, tzinfo=la_tz)) is True


# ------------------------------------------------------------------
# 2. Empty Queue Behavior
# ------------------------------------------------------------------


def test_empty_queue_returns_immediately_with_zero_desk_calls() -> None:
    store = _make_store()
    snapshot_calls = 0
    account_calls = 0

    def _fail_if_called(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        raise AssertionError("LLM provider must not be called when queue is empty")

    def _snapshot_fn() -> dict[str, Any]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return {"account": {"equity": 1000.0}}

    def _account_fn() -> AccountState:
        nonlocal account_calls
        account_calls += 1
        return AccountState(equity_usd=1000.0)

    engine, runner = _build_engine(store, _fail_if_called)
    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        portfolio_snapshot_fn=_snapshot_fn,
        account_state_fn=_account_fn,
    )

    result = dispatcher.process_pending_events(max_events=10)
    assert isinstance(result, DispatchBatchResult)
    assert result.claimed == 0
    assert result.completed == 0
    assert result.failed == 0
    assert result.desk_calls == 0
    assert result.events == ()
    assert len(runner.invocations) == 0
    assert snapshot_calls == 0
    assert account_calls == 0


# ------------------------------------------------------------------
# 3. memo_posted -> Peer Replies -> consensus_approved / revision_requested
# ------------------------------------------------------------------


def test_memo_posted_round_complete_enqueues_consensus_approved() -> None:
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, revision_id = _seed_open_thread(store, peer_desks=peers)

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        for desk in peers:
            if f"desk_id: {desk}" in prompt or f"({desk})" in prompt or desk in prompt:
                return True, _reply_json(desk, "APPROVE"), None
        raise AssertionError(f"Could not match desk in prompt: {prompt[:200]}")

    engine, runner = _build_engine(store, _handler)
    engine.emit_memo_posted_events(
        thread_id=thread_id,
        round_num=1,
        revision_id=revision_id,
        peer_desks=peers,
    )
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)

    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 3
    assert batch.completed == 3
    assert batch.failed == 0
    assert batch.desk_calls == 3
    assert len(runner.invocations) == 3

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"

    # Verify consensus_approved event was enqueued with expected dedup_key
    pending = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending) == 1
    assert pending[0]["event_type"] == "consensus_approved"
    assert pending[0]["round_num"] == 1
    assert pending[0]["dedup_key"] == f"{thread_id}:r1:system:consensus_approved"

    done_events = store.list_thread_events(thread_id, statuses=["done"])
    assert len(done_events) == 3


def test_memo_posted_round_complete_enqueues_revision_requested() -> None:
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, revision_id = _seed_open_thread(store, peer_desks=peers)

    verdicts = {
        "macro_catalyst": ("APPROVE", ()),
        "quant_technicals": ("REVISE", ("Need tighter stop-loss level",)),
        "risk_red_team": ("REVISE", ("Verify earnings date buffer",)),
    }

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        for desk, (verdict, gaps) in verdicts.items():
            if desk in prompt:
                return True, _reply_json(desk, verdict, gaps=gaps), None
        raise AssertionError("Unmatched desk")

    engine, _ = _build_engine(store, _handler)
    engine.emit_memo_posted_events(
        thread_id=thread_id,
        round_num=1,
        revision_id=revision_id,
        peer_desks=peers,
    )
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine, max_rounds=3)

    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 3
    assert batch.completed == 3
    assert batch.failed == 0

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "IN_REVISION"

    pending = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending) == 1
    assert pending[0]["event_type"] == "revision_requested"
    assert pending[0]["target_desk_id"] == "fundamental_balance_sheet"
    assert pending[0]["dedup_key"] == f"{thread_id}:r1:fundamental_balance_sheet:revision_requested"


# ------------------------------------------------------------------
# 4. revision_requested & cio_challenge -> run_single_revision -> Memo v2 + round-2 memo_posted
# ------------------------------------------------------------------


def test_revision_requested_creates_memo_v2_and_enqueues_round2_memo_posted() -> None:
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, revision_id = _seed_open_thread(store, peer_desks=peers, status="IN_REVISION", current_round=1)
    store.save_thread_reply(
        thread_id,
        1,
        "risk_red_team",
        "REVISE",
        revision_id=revision_id,
        confidence=0.8,
        rationale="Tighten stop-loss.",
        gaps=["Tighten stop-loss to 105"],
    )

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        return True, _revision_memo_json("fundamental_balance_sheet", version_num=2), None

    engine, runner = _build_engine(store, _handler)
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="revision_requested",
        target_desk_id="fundamental_balance_sheet",
        round_num=1,
        payload={"revision_id": revision_id, "round_num": 1},
        dedup_key=f"{thread_id}:r1:fundamental_balance_sheet:revision_requested",
    )

    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0
    assert batch.desk_calls == 1
    assert len(runner.invocations) == 1

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["current_round"] == 2
    assert len(detail["revisions"]) == 2
    assert detail["revisions"][-1]["version_num"] == 2

    pending = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending) == 3
    assert {e["event_type"] for e in pending} == {"memo_posted"}
    assert {e["round_num"] for e in pending} == {2}
    assert {e["target_desk_id"] for e in pending} == set(peers)


def test_cio_challenge_passes_body_to_revision_and_emits_round2_events() -> None:
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, _ = _seed_open_thread(store, peer_desks=peers, status="OPEN", current_round=1)
    captured_prompts: list[str] = []

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        captured_prompts.append(prompt)
        return True, _revision_memo_json("fundamental_balance_sheet", version_num=2), None

    engine, _ = _build_engine(store, _handler)
    challenge_text = "Stress-test gross margin compression under tariff shock."
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="cio_challenge",
        target_desk_id="fundamental_balance_sheet",
        round_num=1,
        payload={"cio_challenge_body": challenge_text},
        dedup_key=f"{thread_id}:cio:challenge-1",
    )

    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.desk_calls == 1
    assert len(captured_prompts) == 1
    assert challenge_text in captured_prompts[0]

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert len(detail["revisions"]) == 2
    assert detail["revisions"][-1]["version_num"] == 2

    pending = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending) == 3
    assert {e["round_num"] for e in pending} == {2}


def test_cio_challenge_skipped_on_terminal_thread() -> None:
    store = _make_store()
    thread_id, _ = _seed_open_thread(store, status="KILLED", current_round=1)

    def _fail_if_called(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        raise AssertionError("Terminal thread must not invoke revision LLM")

    engine, runner = _build_engine(store, _fail_if_called)
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="cio_challenge",
        target_desk_id="fundamental_balance_sheet",
        round_num=1,
        payload={"cio_challenge_body": "Should be ignored"},
        dedup_key=f"{thread_id}:cio:terminal-test",
    )

    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0
    assert batch.desk_calls == 0
    assert len(runner.invocations) == 0
    assert batch.events[0].action == "revision_skipped_terminal"


# ------------------------------------------------------------------
# 5. consensus_approved: Market Closed vs Market Open (Fail-Closed AutoExecutionPipeline)
# ------------------------------------------------------------------


def test_consensus_approved_market_closed_queues_without_calling_broker() -> None:
    store = _make_store()
    thread_id, revision_id = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)
    transport = MockMCPTransport(agentic_allowed=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
    auto_executor = AutoExecutionPipeline(
        store=store,
        connector=connector,
        live_execution=True,
    )

    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        target_desk_id=None,
        round_num=1,
        payload={"revision_id": revision_id, "round_num": 1},
        dedup_key=f"{thread_id}:r1:system:consensus_approved",
    )

    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=auto_executor,
        account_state_fn=lambda: AccountState(equity_usd=1000.0),
    )

    # After-hours: Wednesday 18:00 ET
    after_hours = datetime(2026, 4, 15, 18, 0, 0, tzinfo=US_EASTERN_TZ)
    batch = dispatcher.process_pending_events(max_events=10, now=after_hours)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0
    assert batch.events[0].action == "execution_queued_for_market_open"
    assert transport.tool_calls == []

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"
    exec_audit = detail["execution_audit"]
    assert exec_audit["status"] == "queued_for_market_open"
    assert exec_audit["queued_for_market_open"] is True
    assert exec_audit["checked_at"] == after_hours.astimezone(timezone.utc).isoformat()


def test_consensus_approved_market_open_dry_run_and_agentic_fail_closed() -> None:
    store = _make_store()
    market_open = datetime(2026, 4, 15, 11, 0, 0, tzinfo=US_EASTERN_TZ)
    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))

    # Case A: Dry-run (TRADING_COUNCIL_LIVE_EXECUTION unset) -> review only, no place_*
    tid_dry, rev_dry = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)
    transport_dry = MockMCPTransport(agentic_allowed=True)
    connector_dry = RobinhoodMCPConnector(transport=transport_dry, live_writes_enabled=False)
    exec_dry = AutoExecutionPipeline(
        store=store,
        connector=connector_dry,
        env={},  # TRADING_COUNCIL_LIVE_EXECUTION not set
    )
    store.enqueue_thread_event(
        thread_id=tid_dry,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": rev_dry},
        dedup_key=f"{tid_dry}:r1:system:consensus_approved",
    )
    dispatcher_dry = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=exec_dry,
        account_state_fn=lambda: AccountState(equity_usd=1000.0),
    )
    batch_dry = dispatcher_dry.process_pending_events(max_events=10, now=market_open)
    assert batch_dry.completed == 1
    assert batch_dry.failed == 0
    called_tools_dry = [name for name, _ in transport_dry.tool_calls]
    assert "review_equity_order" in called_tools_dry
    assert "place_equity_order" not in called_tools_dry
    detail_dry = store.get_thread_detail(tid_dry)
    assert detail_dry is not None and detail_dry["status"] == "CONSENSUS_APPROVED"

    # Case B: Live enabled, but agentic_allowed=False -> fail-closed without placing
    tid_blocked, rev_blocked = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)
    transport_blocked = MockMCPTransport(agentic_allowed=False)
    connector_blocked = RobinhoodMCPConnector(transport=transport_blocked, live_writes_enabled=True)
    exec_blocked = AutoExecutionPipeline(
        store=store,
        connector=connector_blocked,
        env={"TRADING_COUNCIL_LIVE_EXECUTION": "1"},
    )
    store.enqueue_thread_event(
        thread_id=tid_blocked,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": rev_blocked},
        dedup_key=f"{tid_blocked}:r1:system:consensus_approved",
    )
    dispatcher_blocked = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=exec_blocked,
        account_state_fn=lambda: AccountState(equity_usd=1000.0),
    )
    batch_blocked = dispatcher_blocked.process_pending_events(max_events=10, now=market_open)
    assert batch_blocked.completed == 1
    called_tools_blocked = [name for name, _ in transport_blocked.tool_calls]
    assert "place_equity_order" not in called_tools_blocked
    detail_blocked = store.get_thread_detail(tid_blocked)
    assert detail_blocked is not None
    assert detail_blocked["status"] == "CONSENSUS_APPROVED"
    assert detail_blocked["execution_audit"]["status"] == "rejected_agentic_not_allowed"


def test_consensus_approved_market_open_live_execution_places_order() -> None:
    store = _make_store()
    market_open = datetime(2026, 4, 15, 10, 15, 0, tzinfo=US_EASTERN_TZ)
    thread_id, revision_id = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)
    transport = MockMCPTransport(agentic_allowed=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
    auto_executor = AutoExecutionPipeline(
        store=store,
        connector=connector,
        env={"TRADING_COUNCIL_LIVE_EXECUTION": "1"},
    )
    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": revision_id},
        dedup_key=f"{thread_id}:r1:system:consensus_approved",
    )
    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=auto_executor,
        account_state_fn=lambda: AccountState(equity_usd=1000.0),
    )

    batch = dispatcher.process_pending_events(max_events=10, now=market_open)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0
    called_tools = [name for name, _ in transport.tool_calls]
    assert "review_equity_order" in called_tools
    assert "place_equity_order" in called_tools

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "EXECUTED"


def test_consensus_approved_preserves_open_risk_from_portfolio_snapshot() -> None:
    """When account_state_fn is None, _resolve_account_state must preserve open risk/positions."""
    store = _make_store()
    market_open = datetime(2026, 4, 15, 10, 30, 0, tzinfo=US_EASTERN_TZ)
    # Seeded NVDA memo has risk_usd=20.0 on active sleeve
    thread_id, revision_id = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)
    transport = MockMCPTransport(agentic_allowed=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
    auto_executor = AutoExecutionPipeline(
        store=store,
        connector=connector,
        env={"TRADING_COUNCIL_LIVE_EXECUTION": "1"},
    )
    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": revision_id},
        dedup_key=f"{thread_id}:r1:system:consensus_approved",
    )

    # Snapshot uses equity_usd alias and carries $390 open active risk + 1 experimental position.
    # Adding the $20 risk NVDA trade pushes active risk to $410 > $400 COUNCIL.md cap.
    snapshot = {
        "account": {"equity_usd": 1000.0},
        "positions": [
            {
                "ticker": "AAPL",
                "sleeve": "active",
                "value": 300.0,
                "risk_usd": 350.0,
            },
            {
                "ticker": "SOXL",
                "sleeve": "experimental",
                "value": 80.0,
                "risk_usd": 40.0,
            },
        ],
    }

    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=auto_executor,
        portfolio_snapshot_fn=lambda: snapshot,
        account_state_fn=None,
    )

    resolved = dispatcher._resolve_account_state(snapshot)
    assert resolved.equity_usd == 1000.0
    assert resolved.open_active_positions == 1
    assert resolved.open_active_risk_usd == 390.0
    assert resolved.open_experimental_value_usd == 80.0

    batch = dispatcher.process_pending_events(max_events=10, now=market_open)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0

    called_tools = [name for name, _ in transport.tool_calls]
    assert "review_equity_order" not in called_tools
    assert "place_equity_order" not in called_tools

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"
    assert detail["execution_audit"]["status"] == "rejected_policy"


def test_consensus_approved_skips_stale_round_with_zero_broker_calls() -> None:
    """A stale-round consensus_approved event (round 1 while thread is at round 2) must be skipped."""
    store = _make_store()
    market_open = datetime(2026, 4, 15, 11, 15, 0, tzinfo=US_EASTERN_TZ)
    thread_id, revision_id = _seed_open_thread(
        store,
        status="CONSENSUS_APPROVED",
        current_round=2,
        version_num=2,
    )
    transport = MockMCPTransport(agentic_allowed=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
    auto_executor = AutoExecutionPipeline(
        store=store,
        connector=connector,
        env={"TRADING_COUNCIL_LIVE_EXECUTION": "1"},
    )
    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))
    store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": revision_id, "round_num": 1},
        dedup_key=f"{thread_id}:r1:system:consensus_approved",
    )
    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=auto_executor,
        account_state_fn=lambda: AccountState(equity_usd=1000.0),
    )

    batch = dispatcher.process_pending_events(max_events=10, now=market_open)
    assert batch.claimed == 1
    assert batch.completed == 1
    assert batch.failed == 0
    assert batch.events[0].action == "execution_skipped_stale_round"
    assert batch.events[0].details["current_round"] == 2
    assert batch.events[0].details["event_round"] == 1
    assert transport.tool_calls == []

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"


def test_revision_or_challenge_normalizes_event_type() -> None:
    """_handle_revision_or_challenge normalizes mixed-case/padded event_type consistently."""
    store = _make_store()
    thread_id, _ = _seed_open_thread(store, status="OPEN", current_round=2, version_num=2)

    def _fail_if_called(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        raise AssertionError("Stale revision_requested must not invoke LLM")

    engine, runner = _build_engine(store, _fail_if_called)
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    action, emitted, desk_calls, details = dispatcher._handle_revision_or_challenge(
        {
            "thread_id": thread_id,
            "event_type": "  REVISION_REQUESTED  ",
            "round_num": 1,
        },
        {},
    )
    assert action == "revision_skipped_stale_round"
    assert emitted == ()
    assert desk_calls == 0
    assert details["current_round"] == 2
    assert details["event_round"] == 1
    assert len(runner.invocations) == 0


# ------------------------------------------------------------------
# 6. dedup_key Idempotency & max_rounds = 3 Cap
# ------------------------------------------------------------------


def test_dedup_key_idempotency_prevents_duplicate_events() -> None:
    store = _make_store()
    thread_id, revision_id = _seed_open_thread(store, status="OPEN", current_round=1)
    dedup_key = f"{thread_id}:r1:system:consensus_approved"

    first_id = store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": revision_id},
        dedup_key=dedup_key,
    )
    second_id = store.enqueue_thread_event(
        thread_id=thread_id,
        event_type="consensus_approved",
        round_num=1,
        payload={"revision_id": revision_id},
        dedup_key=dedup_key,
    )
    assert first_id is not None
    assert second_id is None
    assert len(store.list_thread_events(thread_id)) == 1


def test_max_rounds_cap_kills_thread_and_blocks_further_revisions() -> None:
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, revision_id = _seed_open_thread(
        store,
        peer_desks=peers,
        status="IN_REVISION",
        current_round=3,
        version_num=3,
    )

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        for desk in peers:
            if desk in prompt:
                return True, _reply_json(desk, "REVISE", gaps=("Still missing catalyst clarity",)), None
        raise AssertionError("Unmatched desk")

    engine, _ = _build_engine(store, _handler, max_rounds=3)
    engine.emit_memo_posted_events(
        thread_id=thread_id,
        round_num=3,
        revision_id=revision_id,
        peer_desks=peers,
    )
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine, max_rounds=3)

    batch = dispatcher.process_pending_events(max_events=10)
    assert batch.claimed == 3
    assert batch.completed == 3
    assert batch.failed == 0

    detail = store.get_thread_detail(thread_id)
    assert detail is not None
    assert detail["status"] == "KILLED"

    # Must NOT have enqueued any revision_requested or consensus_approved
    pending = store.list_thread_events(thread_id, statuses=["pending"])
    assert pending == []

    # Also verify a direct revision_requested at round 3 is skipped with 0 desk calls
    thread_id_2, rev_id_2 = _seed_open_thread(
        store,
        peer_desks=peers,
        status="IN_REVISION",
        current_round=3,
        version_num=3,
    )
    store.enqueue_thread_event(
        thread_id=thread_id_2,
        event_type="revision_requested",
        target_desk_id="fundamental_balance_sheet",
        round_num=3,
        payload={"revision_id": rev_id_2},
        dedup_key=f"{thread_id_2}:r3:fundamental_balance_sheet:revision_requested",
    )
    batch_2 = dispatcher.process_pending_events(max_events=10)
    assert batch_2.claimed == 1
    assert batch_2.completed == 1
    assert batch_2.desk_calls == 0
    assert batch_2.events[0].action == "revision_skipped_max_rounds"
    detail_2 = store.get_thread_detail(thread_id_2)
    assert detail_2 is not None and detail_2["status"] == "KILLED"


# ------------------------------------------------------------------
# 7. Error Handling & Remaining-Batch Continuation + Domain Isolation
# ------------------------------------------------------------------


def test_exception_fails_single_event_and_continues_batch() -> None:
    store = _make_store()
    good_thread_id, good_rev_id = _seed_open_thread(store, status="CONSENSUS_APPROVED", current_round=1)

    # Event 1: invalid memo_posted missing target_desk_id -> raises ValueError
    bad_eid = store.enqueue_thread_event(
        thread_id=good_thread_id,
        event_type="memo_posted",
        target_desk_id=None,
        round_num=1,
        payload={"revision_id": good_rev_id},
        dedup_key=f"{good_thread_id}:r1:bad:memo_posted",
    )
    # Event 2: valid consensus_approved while market closed -> succeeds
    good_eid = store.enqueue_thread_event(
        thread_id=good_thread_id,
        event_type="consensus_approved",
        target_desk_id=None,
        round_num=1,
        payload={"revision_id": good_rev_id},
        dedup_key=f"{good_thread_id}:r1:system:consensus_approved",
    )
    assert bad_eid is not None and good_eid is not None

    engine, _ = _build_engine(store, lambda p, pr: (False, "", "unused"))
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    closed_time = datetime(2026, 4, 18, 12, 0, 0, tzinfo=US_EASTERN_TZ)  # Saturday

    batch = dispatcher.process_pending_events(max_events=10, now=closed_time)
    assert batch.claimed == 2
    assert batch.failed == 1
    assert batch.completed == 1

    failed_events = store.list_thread_events(good_thread_id, statuses=["failed"])
    done_events = store.list_thread_events(good_thread_id, statuses=["done"])
    assert len(failed_events) == 1
    assert failed_events[0]["event_id"] == bad_eid
    assert "missing target_desk_id" in (failed_events[0]["error_message"] or "")
    assert len(done_events) == 1
    assert done_events[0]["event_id"] == good_eid


def test_domain_isolation_zero_neuros_imports() -> None:
    src_path = Path(__file__).resolve().parent.parent / "src" / "deliberation" / "thread_dispatcher.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("neuros"), f"Forbidden neuros import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("neuros"), f"Forbidden neuros import: {mod}"


# ------------------------------------------------------------------
# 8. v3.1 Slice 4B: TRADING_COUNCIL_MAX_ROUNDS & >3 Rounds Support
# ------------------------------------------------------------------


def test_dispatcher_inherits_engine_max_rounds_and_env_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.deliberation.ic_models import DEFAULT_MAX_ROUNDS, MAX_VERSION_NUM

    store = _make_store()
    toolkit = ResearchToolkit(MockResearchConnector())
    registry = DeskRegistry()
    router = ProviderPoolRouter(registry=registry)

    monkeypatch.delenv("TRADING_COUNCIL_MAX_ROUNDS", raising=False)
    engine_default = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )
    disp_default = ThreadEventDispatcher(store=store, ic_engine=engine_default)
    assert disp_default.max_rounds == DEFAULT_MAX_ROUNDS == 8

    monkeypatch.setenv("TRADING_COUNCIL_MAX_ROUNDS", "6")
    engine_env = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )
    disp_env = ThreadEventDispatcher(store=store, ic_engine=engine_env)
    assert disp_env.max_rounds == 6

    # Fallback to resolve_max_rounds() if ic_engine has no integer max_rounds attribute
    class _StubEngine:
        pass

    disp_stub = ThreadEventDispatcher(store=store, ic_engine=_StubEngine())  # type: ignore[arg-type]
    assert disp_stub.max_rounds == 6

    # Explicit invalid max_rounds raises ValueError
    for bad in (0, -1, MAX_VERSION_NUM + 1, True):
        with pytest.raises(ValueError, match="max_rounds"):
            ThreadEventDispatcher(store=store, ic_engine=engine_env, max_rounds=bad)  # type: ignore[arg-type]


def test_dispatcher_supports_round_4_revision_before_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRADING_COUNCIL_MAX_ROUNDS", "5")
    store = _make_store()
    peers = ("macro_catalyst", "quant_technicals", "risk_red_team")
    thread_id, rev3_id = _seed_open_thread(
        store,
        peer_desks=peers,
        status="IN_REVISION",
        current_round=3,
        version_num=3,
    )

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        if "IC Memo Revision (v4)" in prompt:
            return True, _revision_memo_json("fundamental_balance_sheet", version_num=4), None
        for desk in peers:
            if desk in prompt:
                return True, _reply_json(desk, "REVISE", gaps=("Need v4 sensitivity check",)), None
        raise AssertionError(f"Unmatched prompt: {prompt[:120]}")

    engine = InvestmentCommitteeEngine(
        desk_registry=DeskRegistry(),
        router=ProviderPoolRouter(runner=ScriptedProviderRunner(_handler), registry=DeskRegistry()),
        research_toolkit=ResearchToolkit(MockResearchConnector()),
        store=store,
    )
    assert engine.max_rounds == 5
    dispatcher = ThreadEventDispatcher(store=store, ic_engine=engine)
    assert dispatcher.max_rounds == 5

    # Round 3 peer REVISE replies should enqueue revision_requested (not kill at round 3)
    engine.emit_memo_posted_events(
        thread_id=thread_id,
        round_num=3,
        revision_id=rev3_id,
        peer_desks=peers,
    )
    batch_r3 = dispatcher.process_pending_events(max_events=10)
    assert batch_r3.completed == 3
    assert batch_r3.failed == 0
    detail_r3 = store.get_thread_detail(thread_id)
    assert detail_r3 is not None
    assert detail_r3["status"] == "IN_REVISION"

    pending_rev = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending_rev) == 1
    assert pending_rev[0]["event_type"] == "revision_requested"

    # Dispatch revision_requested -> publishes Memo v4 and enqueues round-4 memo_posted events
    batch_rev4 = dispatcher.process_pending_events(max_events=10)
    assert batch_rev4.completed == 1
    assert batch_rev4.failed == 0
    assert batch_rev4.events[0].action == "revision_published"
    detail_r4 = store.get_thread_detail(thread_id)
    assert detail_r4 is not None
    assert detail_r4["current_round"] == 4
    assert detail_r4["revisions"][-1]["version_num"] == 4

    pending_r4 = store.list_thread_events(thread_id, statuses=["pending"])
    assert len(pending_r4) == 3
    assert all(ev["event_type"] == "memo_posted" and ev["round_num"] == 4 for ev in pending_r4)
