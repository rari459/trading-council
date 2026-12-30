"""Tests for Trading Council v3 Slice 5: Fail-Closed Auto-Execution Pipeline."""

from __future__ import annotations

import ast
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from src.connectors.robinhood_mcp import RobinhoodMCPConnector
from src.council_store import CouncilStore
from src.deliberation.ic_models import InvestmentMemo
from src.execution import (
    LIVE_EXECUTION_ENV_VAR,
    AutoExecutionPipeline,
    is_live_execution_enabled,
    memo_to_order_intent,
)
from src.policy import AccountState, InstrumentType, Sleeve
from workflows.daily_council_pass import run_daily_council_pass


class RecordingMCPTransport:
    """In-memory mocked MCP transport recording every tool call (zero live brokerage writes)."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses: dict[str, Any] = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def called_tools(self) -> list[str]:
        return [name for name, _ in self.calls]

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        args = dict(arguments or {})
        self.calls.append((tool_name, args))
        if tool_name not in self.responses:
            raise AssertionError(f"Unexpected MCP tool call: {tool_name!r} with {args!r}")
        resp = self.responses[tool_name]
        if isinstance(resp, Exception):
            raise resp
        if callable(resp):
            return resp(args)
        return resp


def _make_store() -> CouncilStore:
    store = CouncilStore(":memory:")
    store.init_schema()
    return store


def _seed_approved_thread(
    store: CouncilStore,
    *,
    symbol: str | None = "NVDA",
    memo_kind: str = "trade_pick",
    trade_params: dict[str, Any] | None = None,
    status: str = "CONSENSUS_APPROVED",
    title: str = "NVDA pullback swing",
) -> tuple[str, str]:
    tid = store.create_thread(
        title=title,
        originating_desk="quant_technicals",
        memo_kind=memo_kind,
        symbol=symbol,
        status=status,
        current_round=1,
    )
    default_params: dict[str, Any]
    if memo_kind == "strategy":
        default_params = {
            "rules": "Buy pullbacks to 20DMA in uptrending leaders.",
            "universe": ["NVDA", "MSFT", "AMD"],
            "entry_signal": "RSI < 40 and price > 50DMA",
            "exit_signal": "Trailing 8% stop or RSI > 72",
            "risk_budget_usd": 100.0,
        }
    else:
        default_params = {
            "action": "buy",
            "asset_type": "stock",
            "sleeve": "active",
            "entry_price": 100.0,
            "stop_price": 90.0,
            "target_price": 125.0,
            "quantity": 1.5,
            "notional_usd": 150.0,
            "risk_usd": 15.0,
        }
    rid = store.save_memo_revision(
        tid,
        version_num=1,
        desk_id="quant_technicals",
        thesis="Strong earnings momentum with defined stop risk.",
        memo_kind=memo_kind,
        evidence=[{"metric": "eps_growth", "value": "35%"}],
        trade_params=trade_params if trade_params is not None else default_params,
        bear_case="Valuation compression on macro slowdown.",
        update_thread=True,
    )
    return tid, rid


def _healthy_account_state(
    *,
    equity_usd: float = 2000.0,
    open_active_risk_usd: float = 50.0,
    open_active_positions: int = 1,
) -> AccountState:
    return AccountState(
        equity_usd=equity_usd,
        open_active_risk_usd=open_active_risk_usd,
        open_active_positions=open_active_positions,
    )


def _base_transport_responses(*, agentic_allowed: Any = True, recent_orders: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    account_payload: dict[str, Any] = {
        "equity": 2000.0,
        "buying_power": 1500.0,
        "cash": 1500.0,
        "account_nickname": "MCP",
    }
    if agentic_allowed is not _OMIT:
        account_payload["agentic_allowed"] = agentic_allowed
    return {
        "get_account": {"account": account_payload},
        "get_recent_orders": {"orders": recent_orders or []},
        "review_equity_order": {"approved": True, "estimated_cost": 150.0},
        "place_equity_order": {"status": "queued", "order_id": "rh-ord-001"},
        "review_option_order": {"approved": True, "estimated_cost": 80.0},
        "place_option_order": {"status": "queued", "order_id": "rh-opt-001"},
    }


_OMIT = object()


class TestMemoToOrderIntent:
    def test_maps_trade_pick_stock_dict_and_investment_memo(self) -> None:
        rev = {
            "memo_kind": "trade_pick",
            "trade_params": {
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 90.0,
                "target_price": 125.0,
                "quantity": 1.5,
                "risk_usd": 15.0,
            },
        }
        intent = memo_to_order_intent(rev, symbol="nvda", trade_date=date(2026, 4, 15))
        assert intent is not None
        assert intent.ticker == "NVDA"
        assert intent.side == "buy"
        assert intent.sleeve == Sleeve.ACTIVE
        assert intent.instrument == InstrumentType.STOCK
        assert intent.notional_usd == 150.0
        assert intent.risk_usd == 15.0
        assert intent.is_closing is False

        memo_obj = InvestmentMemo(
            desk_id="quant_technicals",
            version_num=1,
            memo_kind="trade_pick",
            title="NVDA swing",
            symbol="NVDA",
            thesis="Strong setup",
            evidence=[{"k": "v"}],
            trade_params={
                "action": "buy",
                "asset_type": "stock",
                "entry_price": 100.0,
                "stop_price": 90.0,
                "target_price": 125.0,
                "quantity": 1.0,
                "risk_usd": 10.0,
            },
            bear_case="Macro risk",
            citations=[{"tool": "get_equity_quotes"}],
        )
        intent2 = memo_to_order_intent(memo_obj, trade_date=date(2026, 4, 15))
        assert intent2 is not None
        assert intent2.ticker == "NVDA"
        assert intent2.notional_usd == 100.0
        assert intent2.risk_usd == 10.0

    def test_maps_option_trade_pick_and_computes_dte_from_expiration(self) -> None:
        rev = {
            "memo_kind": "trade_pick",
            "trade_params": {
                "action": "buy_to_open",
                "asset_type": "long_option",
                "sleeve": "active",
                "entry_price": 0.80,
                "stop_price": 0.40,
                "target_price": 1.60,
                "quantity": 1,
                "open_interest": 350,
                "bid_price": 0.78,
                "ask_price": 0.82,
                "expiration_date": "2026-06-19",
            },
        }
        intent = memo_to_order_intent(rev, symbol="AMD", trade_date=date(2026, 4, 15))
        assert intent is not None
        assert intent.instrument == InstrumentType.LONG_OPTION
        assert intent.notional_usd == 80.0
        assert intent.risk_usd == 80.0
        assert intent.open_interest == 350
        assert intent.dte == 65

    def test_returns_none_for_strategy_memo(self) -> None:
        rev = {
            "memo_kind": "strategy",
            "trade_params": {
                "rules": "Trend pullback",
                "universe": ["SPY", "QQQ"],
                "entry_signal": "20DMA bounce",
                "exit_signal": "10% stop",
                "risk_budget_usd": 100.0,
            },
        }
        assert memo_to_order_intent(rev, symbol=None) is None

    def test_rejects_malformed_trade_pick(self) -> None:
        with pytest.raises(ValueError, match="ticker/symbol"):
            memo_to_order_intent({"memo_kind": "trade_pick", "trade_params": {"action": "buy", "asset_type": "stock"}})
        with pytest.raises(ValueError, match="invalid action"):
            memo_to_order_intent({"memo_kind": "trade_pick", "symbol": "NVDA", "trade_params": {"action": "hold", "asset_type": "stock"}})

    def test_rejects_mismatched_notional_vs_quantity_and_entry_price(self) -> None:
        rev = {
            "memo_kind": "trade_pick",
            "symbol": "NVDA",
            "trade_params": {
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 95.0,
                "quantity": 10,
                "notional_usd": 50.0,
                "risk_usd": 25.0,
            },
        }
        with pytest.raises(ValueError, match="mismatches"):
            memo_to_order_intent(rev, trade_date=date(2026, 4, 15))

    def test_rejects_zero_risk_on_non_closing_trade_pick(self) -> None:
        rev = {
            "memo_kind": "trade_pick",
            "symbol": "NVDA",
            "trade_params": {
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 95.0,
                "quantity": 1.0,
                "notional_usd": 100.0,
                "risk_usd": 0.0,
            },
        }
        with pytest.raises(ValueError, match="risk_usd > 0"):
            memo_to_order_intent(rev, trade_date=date(2026, 4, 15))

        closing_rev = {
            "memo_kind": "trade_pick",
            "symbol": "NVDA",
            "trade_params": {
                "action": "sell_to_close",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "quantity": 1.0,
                "notional_usd": 100.0,
                "risk_usd": 0.0,
            },
        }
        closing_intent = memo_to_order_intent(closing_rev, trade_date=date(2026, 4, 15))
        assert closing_intent is not None
        assert closing_intent.is_closing is True
        assert closing_intent.risk_usd == 0.0


class TestAutoExecutionPipeline:
    def test_dry_run_default_reviews_without_placing_and_persists_audit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(LIVE_EXECUTION_ENV_VAR, raising=False)
        assert is_live_execution_enabled() is False

        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is True
        assert outcome.dry_run is True
        assert outcome.live_requested is False
        assert outcome.status == "dry_run_reviewed"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert "review_equity_order" in transport.called_tools
        assert "place_equity_order" not in transport.called_tools

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["policy_audit"]["allowed"] is True
        assert detail["execution_audit"]["status"] == "dry_run_reviewed"
        assert detail["execution_audit"]["dry_run"] is True
        assert "dry_run_audit" in detail["execution_audit"]
        assert detail["execution_audit"]["dry_run_audit"]["review_response"]["approved"] is True

    def test_live_execution_places_order_and_marks_thread_executed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        assert is_live_execution_enabled() is True

        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is True
        assert outcome.dry_run is False
        assert outcome.live_requested is True
        assert outcome.status == "executed"
        assert outcome.thread_status == "EXECUTED"
        assert transport.called_tools == [
            "get_account",
            "get_recent_orders",
            "review_equity_order",
            "place_equity_order",
        ]

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "EXECUTED"
        assert detail["policy_audit"]["allowed"] is True
        assert detail["execution_audit"]["status"] == "executed"
        assert detail["execution_audit"]["place_response"]["order_id"] == "rh-ord-001"

    def test_live_execution_option_uses_review_and_place_option_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(
            store,
            symbol="AMD",
            trade_params={
                "action": "buy_to_open",
                "asset_type": "long_option",
                "sleeve": "active",
                "entry_price": 0.80,
                "stop_price": 0.40,
                "target_price": 1.60,
                "quantity": 1,
                "open_interest": 250,
                "bid_price": 0.78,
                "ask_price": 0.82,
                "dte": 45,
                "expiration_date": "2026-06-19",
                "strike_price": 150.0,
                "option_type": "call",
            },
        )
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.thread_status == "EXECUTED"
        assert "review_option_order" in transport.called_tools
        assert "place_option_order" in transport.called_tools
        assert "place_equity_order" not in transport.called_tools

    def test_fail_closed_on_agentic_allowed_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=False))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is False
        assert outcome.status == "rejected_agentic_not_allowed"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert outcome.agentic_allowed is False
        assert transport.called_tools == ["get_account"]

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["execution_audit"]["status"] == "rejected_agentic_not_allowed"
        assert detail["execution_audit"]["agentic_allowed"] is False

    def test_fail_closed_on_non_bool_string_agentic_allowed_records_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed="false"))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is False
        assert outcome.status == "rejected_agentic_not_allowed"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert outcome.agentic_allowed is False
        assert transport.called_tools == ["get_account"]

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["execution_audit"]["status"] == "rejected_agentic_not_allowed"
        assert detail["execution_audit"]["agentic_allowed"] is False

    def test_fail_closed_on_missing_agentic_allowed_when_live_requested(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=_OMIT))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is False
        assert outcome.status == "rejected_agentic_not_allowed"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert "review_equity_order" not in transport.called_tools
        assert "place_equity_order" not in transport.called_tools

    def test_fail_closed_on_policy_rejection_banned_ticker_googl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="GOOGL", title="GOOGL breakout")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is False
        assert outcome.status == "rejected_policy"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert transport.called_tools == []

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["policy_audit"]["allowed"] is False
        assert "banned_ticker" in detail["policy_audit"]["violation_rules"]
        assert detail["execution_audit"]["status"] == "rejected_policy"

    def test_fail_closed_on_policy_rejection_active_risk_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(
            store,
            symbol="NVDA",
            trade_params={
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 80.0,
                "target_price": 140.0,
                "quantity": 1.75,
                "notional_usd": 175.0,
                "risk_usd": 35.0,
            },
        )
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        # 380 + 35 = 415 > $400 account active risk cap
        outcome = pipeline.execute_thread(
            tid, _healthy_account_state(open_active_risk_usd=380.0)
        )

        assert outcome.allowed is False
        assert outcome.status == "rejected_policy"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert transport.called_tools == []

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert "account_active_risk_cap" in detail["policy_audit"]["violation_rules"]
        assert detail["execution_audit"]["status"] == "rejected_policy"

    def test_fail_closed_on_duplicate_open_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(
            _base_transport_responses(
                agentic_allowed=True,
                recent_orders=[
                    {
                        "id": "ord-open-99",
                        "symbol": "NVDA",
                        "side": "buy",
                        "state": "confirmed",
                    }
                ],
            )
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is False
        assert outcome.status == "rejected_duplicate"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert "review_equity_order" not in transport.called_tools
        assert "place_equity_order" not in transport.called_tools

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["execution_audit"]["status"] == "rejected_duplicate"
        assert "ord-open-99" in (detail["execution_audit"]["error"] or "")

    def test_strategy_memo_records_clean_skip_without_brokerage_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        tid, _ = _seed_approved_thread(
            store,
            symbol=None,
            memo_kind="strategy",
            title="S23 Pullback Strategy",
        )
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(tid, _healthy_account_state())

        assert outcome.allowed is True
        assert outcome.memo_kind == "strategy"
        assert outcome.status == "skipped_non_order_strategy"
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert transport.called_tools == []

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["execution_audit"]["status"] == "skipped_non_order_strategy"
        assert detail["execution_audit"]["attempted_execution"] is False

    def test_execute_approved_threads_advances_cumulative_risk(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        store = _make_store()
        _seed_approved_thread(
            store,
            symbol="NVDA",
            trade_params={
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 80.0,
                "target_price": 130.0,
                "quantity": 1.5,
                "notional_usd": 150.0,
                "risk_usd": 30.0,
            },
        )
        _seed_approved_thread(
            store,
            symbol="AMD",
            trade_params={
                "action": "buy",
                "asset_type": "stock",
                "sleeve": "active",
                "entry_price": 100.0,
                "stop_price": 80.0,
                "target_price": 130.0,
                "quantity": 1.5,
                "notional_usd": 150.0,
                "risk_usd": 30.0,
            },
        )
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        # 360 + 30 = 390 (passes), 390 + 30 = 420 > 400 (rejected)
        outcomes = pipeline.execute_approved_threads(
            _healthy_account_state(open_active_risk_usd=360.0)
        )
        statuses = sorted(o.status for o in outcomes)
        assert statuses == ["executed", "rejected_policy"]
        assert transport.called_tools.count("place_equity_order") == 1


class TestDailyCouncilPassV3Wiring:
    def test_daily_council_pass_runs_v3_auto_execution_when_threads_exist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(LIVE_EXECUTION_ENV_VAR, raising=False)
        data_file = tmp_path / "data.json"
        data_file.write_text(
            json.dumps(
                {
                    "account": {"equity": 2000.0, "cash": 1500.0, "agentic_allowed": True},
                    "positions": [],
                    "strategies": [],
                }
            ),
            encoding="utf-8",
        )
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        rec = run_daily_council_pass(
            run_date="2026-04-15",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
        )
        content = rec["content"]
        assert rec["metadata"]["v3_ic"] is True
        assert content["dry_run"] is True
        assert len(content["v3_executions"]) == 1
        assert content["v3_executions"][0]["thread_id"] == tid
        assert content["v3_executions"][0]["status"] == "dry_run_reviewed"
        assert "place_equity_order" not in transport.called_tools

    def test_daily_council_pass_v3_runs_ic_revision_then_live_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        data_file = tmp_path / "data.json"
        data_file.write_text(
            json.dumps(
                {
                    "account": {"equity": 2000.0, "cash": 1500.0, "agentic_allowed": True},
                    "positions": [],
                    "strategies": [],
                }
            ),
            encoding="utf-8",
        )
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA", status="IN_REVISION")

        class StubICEngine:
            def __init__(self, target_store: CouncilStore) -> None:
                self.store = target_store
                self.revised_ids: list[str] = []

            def run_revision_loop(self, thread_id: str, **kwargs: Any) -> list[Any]:
                self.revised_ids.append(thread_id)
                self.store.update_thread_status(thread_id, "CONSENSUS_APPROVED", current_round=2)
                return [{"round": 2}]

        ic_engine = StubICEngine(store)
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=True))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        rec = run_daily_council_pass(
            run_date="2026-04-15",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
            ic_engine=ic_engine,
            v3_mode=True,
        )
        content = rec["content"]
        assert ic_engine.revised_ids == [tid]
        assert content["dry_run"] is False
        assert len(content["v3_revisions"]) == 1
        assert content["v3_revisions"][0]["final_status"] == "CONSENSUS_APPROVED"
        assert len(content["v3_executions"]) == 1
        assert content["v3_executions"][0]["thread_status"] == "EXECUTED"
        assert "place_equity_order" in transport.called_tools

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "EXECUTED"

    def test_daily_council_pass_does_not_trust_stale_data_json_agentic_allowed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        data_file = tmp_path / "data.json"
        data_file.write_text(
            json.dumps(
                {
                    "account": {"equity": 2000.0, "cash": 1500.0, "agentic_allowed": True},
                    "positions": [],
                    "strategies": [],
                }
            ),
            encoding="utf-8",
        )
        store = _make_store()
        tid, _ = _seed_approved_thread(store, symbol="NVDA")
        transport = RecordingMCPTransport(_base_transport_responses(agentic_allowed=False))
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        rec = run_daily_council_pass(
            run_date="2026-04-15",
            data_json_path=str(data_file),
            live_sync=False,
            store=store,
            connector=connector,
        )
        content = rec["content"]
        assert len(content["v3_executions"]) == 1
        execution = content["v3_executions"][0]
        assert execution["thread_id"] == tid
        assert execution["status"] == "rejected_agentic_not_allowed"
        assert execution["allowed"] is False
        assert execution["agentic_allowed"] is False
        assert execution["thread_status"] == "CONSENSUS_APPROVED"
        assert "get_account" in transport.called_tools
        assert "place_equity_order" not in transport.called_tools
        assert "place_option_order" not in transport.called_tools


def test_execution_package_has_zero_neuros_imports() -> None:
    exec_dir = Path(__file__).resolve().parents[1] / "src" / "execution"
    for py_file in exec_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), f"Forbidden import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("neuros"), f"Forbidden import in {py_file}"
