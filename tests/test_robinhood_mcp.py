"""Unit tests for the fail-closed Robinhood Trading MCP connector.

100% mocked transport — ZERO live network or brokerage calls.
"""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import date
from typing import Any
from unittest import mock

import pytest

from src.connectors import (
    DEFAULT_ROBINHOOD_MCP_URL,
    ExecutionResult,
    JsonRpcMCPTransport,
    MCPTransport,
    MCPTransportError,
    RobinhoodMCPConnector,
)
from src.policy import (
    AccountState,
    InstrumentType,
    OrderIntent,
    PolicyEngine,
    Sleeve,
    WashSaleRecord,
)
from workflows._position_helpers import (
    extract_current_price,
    extract_stop_price,
    total_active_risk_usd,
)


class MockMCPTransport:
    """In-memory mock MCPTransport recording every call in strict order."""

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
        handler = self.responses.get(tool_name)
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(args)
        return handler


def _healthy_account() -> AccountState:
    return AccountState(
        equity_usd=1850.0,
        open_active_risk_usd=100.0,
        open_active_positions=2,
        open_experimental_value_usd=50.0,
        new_trades_this_week=2,
        day_trades_last_5_trading_days=0,
    )


def _valid_equity_intent(ticker: str = "NVO", side: str = "buy") -> OrderIntent:
    return OrderIntent(
        ticker=ticker,
        side=side,
        sleeve=Sleeve.ACTIVE,
        instrument=InstrumentType.STOCK,
        notional_usd=150.0,
        risk_usd=20.0,
        trade_date=date(2026, 12, 30),
    )


def _valid_option_intent(ticker: str = "NVDA", dte: int = 35) -> OrderIntent:
    return OrderIntent(
        ticker=ticker,
        side="buy",
        sleeve=Sleeve.ACTIVE,
        instrument=InstrumentType.LONG_OPTION,
        notional_usd=80.0,
        risk_usd=80.0,
        open_interest=500,
        bid_price=1.95,
        ask_price=2.05,
        dte=dte,
        trade_date=date(2026, 12, 30),
    )


# ---------------------------------------------------------------------------
# Read-only portfolio sync
# ---------------------------------------------------------------------------


class TestReadOnlyPortfolioSync:
    def test_get_account_snapshot_normalizes_fields(self) -> None:
        transport = MockMCPTransport(
            {
                "get_account": {
                    "account": {
                        "total_equity": "1848.91",
                        "buying_power": "250.50",
                        "cash_balance": "50.00",
                        "nickname": "MCP",
                    }
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        assert isinstance(transport, MCPTransport)

        snap = conn.get_account_snapshot()
        assert snap == {
            "equity": 1848.91,
            "buying_power": 250.5,
            "cash": 50.0,
            "account_nickname": "MCP",
        }
        assert transport.called_tools == ["get_account"]

    def test_get_account_snapshot_fails_closed_on_missing_equity(self) -> None:
        transport = MockMCPTransport({"get_account": {"cash": 50.0}})
        conn = RobinhoodMCPConnector(transport=transport)
        with pytest.raises(MCPTransportError, match="equity"):
            conn.get_account_snapshot()

    def test_get_positions_normalized_for_data_json_and_position_helpers(self) -> None:
        transport = MockMCPTransport(
            {
                "get_positions": {
                    "positions": [
                        {
                            "symbol": "nvo",
                            "quantity": "4",
                            "average_buy_price": "41.38",
                            "last_trade_price": "38.79",
                            "sleeve": "Swing",
                            "strategy": "S1",
                            "plan": "Stop: close <= $38.40 (GTC stop $36.90 resting)",
                        },
                        {
                            "symbol": "LLY",
                            "quantity": "0.129278",
                            "average_buy_price": "1229.91",
                            "last_trade_price": "1314.56",
                            "sleeve": "Long-term",
                            "strategy": "S2",
                        },
                        # Closed zero-share row should be skipped
                        {
                            "symbol": "TSM",
                            "quantity": "0",
                            "average_buy_price": "100.00",
                            "last_trade_price": "105.00",
                        },
                    ]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        positions = conn.get_positions()

        assert len(positions) == 2
        nvo = positions[0]
        assert nvo["ticker"] == "NVO"
        assert nvo["shares"] == 4.0
        assert nvo["avg"] == 41.38
        assert nvo["price"] == 38.79
        assert nvo["current_price"] == 38.79
        assert nvo["cost"] == 165.52
        assert nvo["value"] == 155.16
        assert nvo["sleeve"] == "Swing"

        # Verify direct compatibility with workflows/_position_helpers.py
        assert extract_current_price(nvo) == 38.79
        assert extract_stop_price(nvo) == 38.40
        # cost=165.52, stop_value=38.40*4=153.60 -> risk=11.92
        assert total_active_risk_usd(positions) == 11.92

    def test_build_account_state_from_live_sync(self) -> None:
        transport = MockMCPTransport(
            {
                "get_account": {
                    "equity": 1800.0,
                    "buying_power": 300.0,
                    "cash": 100.0,
                    "account_nickname": "MCP",
                },
                "get_positions": [
                    {
                        "ticker": "NVO",
                        "shares": 4,
                        "avg": 41.0,
                        "price": 40.0,
                        "cost": 164.0,
                        "value": 160.0,
                        "sleeve": "Swing",
                        "stop_price": 38.0,  # risk = 164 - 152 = 12.0
                    },
                    {
                        "ticker": "AMD",
                        "shares": 1,
                        "avg": 120.0,
                        "price": 125.0,
                        "cost": 120.0,
                        "value": 125.0,
                        "sleeve": "Active",
                        "risk_usd": 25.0,
                    },
                    {
                        "ticker": "PLTR",
                        "shares": 1,
                        "avg": 60.0,
                        "price": 65.0,
                        "cost": 60.0,
                        "value": 65.0,
                        "sleeve": "Experimental",
                        "risk_usd": 15.0,
                    },
                    {
                        "ticker": "MSFT",
                        "shares": 0.5,
                        "avg": 400.0,
                        "price": 420.0,
                        "sleeve": "Long-term",
                    },
                ],
            }
        )
        wash = (
            WashSaleRecord(
                ticker="TSLA",
                sale_date=date(2026, 12, 20),
                account="AI-informed",
                realized_loss_usd=-45.0,
            ),
        )
        conn = RobinhoodMCPConnector(transport=transport)
        state = conn.build_account_state(
            new_trades_this_week=4,
            day_trades_last_5_trading_days=1,
            recent_loss_sales=wash,
        )

        assert state.equity_usd == 1800.0
        assert state.open_active_positions == 2
        assert state.open_active_risk_usd == 52.0  # 12 + 25 + 15
        assert state.open_experimental_value_usd == 65.0
        assert state.new_trades_this_week == 4
        assert state.day_trades_last_5_trading_days == 1
        assert state.recent_loss_sales == wash


# ---------------------------------------------------------------------------
# PolicyEngine enforcement (zero MCP write calls)
# ---------------------------------------------------------------------------


class TestPolicyEnforcementBeforeMCP:
    def test_blocks_banned_ticker_googl_with_zero_mcp_calls(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="GOOGL"),
            _healthy_account(),
            {"symbol": "GOOGL", "side": "buy", "amount": 100.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "banned_ticker" in result.policy_decision.violation_rules
        assert transport.calls == []

    def test_blocks_kill_switch_equity_at_or_below_500(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
        low_equity_account = AccountState(equity_usd=500.0)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO"),
            low_equity_account,
            {"symbol": "NVO", "side": "buy", "amount": 50.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "kill_switch_stop" in result.policy_decision.violation_rules
        assert transport.calls == []

    def test_blocks_active_risk_breach_over_400(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
        high_risk_account = AccountState(equity_usd=2000.0, open_active_risk_usd=390.0)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO"),  # risk_usd=20 -> 410 > 400
            high_risk_account,
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "account_active_risk_cap" in result.policy_decision.violation_rules
        assert transport.calls == []

    def test_blocks_naked_short_option(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
        naked_short = OrderIntent(
            ticker="NVDA",
            side="sell",
            sleeve=Sleeve.ACTIVE,
            instrument=InstrumentType.SHORT_OPTION,
            notional_usd=80.0,
            risk_usd=40.0,
            is_covered=False,
            open_interest=500,
            bid_price=1.95,
            ask_price=2.05,
        )

        result = conn.execute_order(
            naked_short,
            _healthy_account(),
            {"symbol": "NVDA", "side": "sell"},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "naked_short_banned" in result.policy_decision.violation_rules
        assert transport.calls == []

    def test_blocks_long_option_under_21_dte(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_option_intent(ticker="NVDA", dte=14),
            _healthy_account(),
            {"symbol": "NVDA", "side": "buy"},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "long_option_min_dte" in result.policy_decision.violation_rules
        assert transport.calls == []


# ---------------------------------------------------------------------------
# Duplicate-order guard
# ---------------------------------------------------------------------------


class TestDuplicateOrderGuard:
    def test_blocks_duplicate_open_order_never_calls_review_or_place(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [
                    {
                        "id": "ord-123",
                        "symbol": "NVO",
                        "side": "buy",
                        "state": "confirmed",
                    }
                ],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "ord-999", "status": "queued"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_duplicate"
        assert "ord-123" in (result.error or "")
        assert transport.called_tools == ["get_recent_orders"]

    def test_ignores_filled_or_cancelled_historical_orders(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [
                    {"id": "ord-1", "symbol": "NVO", "side": "buy", "state": "filled"},
                    {"id": "ord-2", "symbol": "NVO", "side": "buy", "state": "cancelled"},
                    {"id": "ord-3", "symbol": "NVO", "side": "sell", "state": "open"},
                ],
                "review_equity_order": {"ok": True, "review_id": "rev-1"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
        )

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]


# ---------------------------------------------------------------------------
# Strict review -> place order & dry-run / live_writes_enabled gates
# ---------------------------------------------------------------------------


class TestReviewBeforePlaceAndSafetyGates:
    def test_strict_call_order_equity_live_write(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True, "estimated_cost": 150.0},
                "place_equity_order": {"id": "ord-live-1", "status": "queued"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert isinstance(result, ExecutionResult)
        assert result.allowed is True
        assert result.status == "placed"
        assert result.dry_run is False
        assert result.review_response == {"ok": True, "estimated_cost": 150.0}
        assert result.place_response == {"id": "ord-live-1", "status": "queued"}
        assert result.error is None
        assert transport.called_tools == [
            "get_recent_orders",
            "review_equity_order",
            "place_equity_order",
        ]

    def test_strict_call_order_option_live_write(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_option_order": {"ok": True, "review_id": "opt-rev-1"},
                "place_option_order": {"id": "opt-ord-1", "status": "queued"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_option_intent(ticker="NVDA", dte=35),
            _healthy_account(),
            {"symbol": "NVDA", "contracts": 1, "limit_price": 2.00},
            dry_run=False,
        )

        assert result.allowed is True
        assert result.status == "placed"
        assert transport.called_tools == [
            "get_recent_orders",
            "review_option_order",
            "place_option_order",
        ]

    def test_review_rejection_never_calls_place(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": False, "reason": "Insufficient buying power"},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_review"
        assert "Insufficient buying power" in (result.error or "")
        assert result.place_response is None
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]

    def test_review_exception_never_calls_place(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": MCPTransportError("timeout during review"),
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "error_review"
        assert "timeout during review" in (result.error or "")
        assert result.place_response is None
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]

    def test_dry_run_default_stops_after_review_even_when_live_enabled(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        # dry_run defaults to True
        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
        )

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert result.dry_run is True
        assert result.place_response is None
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]

    def test_live_writes_disabled_by_default_stops_after_review_even_when_dry_run_false(
        self,
    ) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        # live_writes_enabled defaults to False
        conn = RobinhoodMCPConnector(transport=transport)
        assert conn.live_writes_enabled is False

        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert result.dry_run is True
        assert result.place_response is None
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]


# ---------------------------------------------------------------------------
# Fail-closed transport error handling
# ---------------------------------------------------------------------------


class TestFailClosedTransport:
    def test_recent_orders_transport_exception_fails_closed(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": RuntimeError("connection reset by peer"),
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
            policy_engine=PolicyEngine(),
        )

        assert result.allowed is False
        assert result.status == "error_transport"
        assert "connection reset by peer" in (result.error or "")
        assert transport.called_tools == ["get_recent_orders"]

    def test_place_exception_returns_error_place(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": MCPTransportError("503 service unavailable"),
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "error_place"
        assert result.review_response == {"ok": True}
        assert result.place_response is None
        assert "503 service unavailable" in (result.error or "")

    def test_jsonrpc_transport_rejects_non_https_endpoint(self) -> None:
        with pytest.raises(MCPTransportError, match="HTTPS"):
            JsonRpcMCPTransport(endpoint="http://agent.robinhood.com/mcp/trading")

    def test_jsonrpc_transport_fails_closed_on_http_and_rpc_errors(self) -> None:
        transport = JsonRpcMCPTransport(endpoint=DEFAULT_ROBINHOOD_MCP_URL, auth_token="tok")

        # HTTP 401 unauthorized
        http_err = urllib.error.HTTPError(
            DEFAULT_ROBINHOOD_MCP_URL, 401, "Unauthorized", {}, io.BytesIO(b"")
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_err):
            with pytest.raises(MCPTransportError, match="HTTP error 401"):
                transport.call_tool("get_account")

        # Timeout
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with pytest.raises(MCPTransportError, match="timeout"):
                transport.call_tool("get_account")

        # JSON-RPC error payload
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "auth expired"}}
        ).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            with pytest.raises(MCPTransportError, match="auth expired"):
                transport.call_tool("get_account")

        # MCP structuredContent happy path (mocked)
        ok_resp = mock.MagicMock()
        ok_resp.status = 200
        ok_resp.read.return_value = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {"structuredContent": {"equity": 1900.0, "cash": 100.0}},
            }
        ).encode("utf-8")
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False
        with mock.patch("urllib.request.urlopen", return_value=ok_resp):
            assert transport.call_tool("get_account") == {"equity": 1900.0, "cash": 100.0}


# ---------------------------------------------------------------------------
# Fail-closed hardening guards (NEU-160)
# ---------------------------------------------------------------------------


class TestHardeningGuards:
    @pytest.mark.parametrize(
        "key,bad_value",
        [
            ("symbol", "GOOGL"),
            ("ticker", "AAPL"),
            ("chain_symbol", "GOOG"),
            ("underlying_symbol", "GOOGL270115C00200000"),
            ("symbol", ""),
        ],
    )
    def test_order_params_ticker_mismatch_fails_closed_zero_mcp_calls(
        self, key: str, bad_value: str
    ) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {key: bad_value, "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert key in (result.error or "")
        assert transport.calls == []

    @pytest.mark.parametrize(
        "key,bad_value",
        [
            ("side", "sell"),
            ("direction", "sell"),
            ("action", "sell"),
            ("side", ""),
        ],
    )
    def test_order_params_side_mismatch_fails_closed_zero_mcp_calls(
        self, key: str, bad_value: str
    ) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", key: bad_value, "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert key in (result.error or "")
        assert transport.calls == []

    def test_order_params_matching_occ_symbol_and_case_insensitive_side_allowed(self) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_option_order": {"ok": True},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        result = conn.execute_order(
            _valid_option_intent(ticker="NVDA", dte=35),
            _healthy_account(),
            {
                "symbol": "NVDA270115C00150000",
                "underlying_symbol": "nvda",
                "side": " BUY ",
                "contracts": 1,
            },
        )

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert transport.called_tools == ["get_recent_orders", "review_option_order"]

    @pytest.mark.parametrize(
        "order_state",
        ["unknown", "submitted", "pending_cancel", "triggering", "", None],
    )
    def test_duplicate_guard_fails_closed_on_unrecognized_or_missing_states(
        self, order_state: str | None
    ) -> None:
        order_entry: dict[str, Any] = {"id": "ord-ambig", "symbol": "NVO", "side": "buy"}
        if order_state is not None:
            order_entry["state"] = order_state

        transport = MockMCPTransport(
            {
                "get_recent_orders": [order_entry],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_duplicate"
        assert transport.called_tools == ["get_recent_orders"]

    @pytest.mark.parametrize(
        "terminal_state",
        ["filled", "cancelled", "canceled", "rejected", "failed", "expired", "voided"],
    )
    def test_duplicate_guard_ignores_all_terminal_states(self, terminal_state: str) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [
                    {"id": "ord-term", "symbol": "NVO", "side": "buy", "state": terminal_state}
                ],
                "review_equity_order": {"ok": True},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0},
        )

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]

    def test_build_account_state_counts_unlabelled_positions_conservatively(self) -> None:
        transport = MockMCPTransport(
            {
                "get_account": {"equity": 1900.0, "buying_power": 400.0, "cash": 200.0},
                "get_positions": [
                    # Raw MCP position with no sleeve -> must count as active risk & position
                    {
                        "symbol": "NVDA",
                        "quantity": "2",
                        "average_buy_price": "195.00",
                        "last_trade_price": "200.00",
                    },
                    # Explicit empty sleeve -> also counts as active risk & position
                    {
                        "symbol": "AMD",
                        "quantity": "1",
                        "average_buy_price": "100.00",
                        "last_trade_price": "95.00",
                        "sleeve": "",
                        "stop_price": 80.0,  # risk = 100 - 80 = 20
                    },
                    # Non-active sleeves must be excluded
                    {
                        "symbol": "MSFT",
                        "quantity": "1",
                        "average_buy_price": "400.00",
                        "last_trade_price": "410.00",
                        "sleeve": "Long-term",
                    },
                    {
                        "symbol": "SGOV",
                        "quantity": "2",
                        "average_buy_price": "100.00",
                        "last_trade_price": "100.00",
                        "sleeve": "Cash parking",
                    },
                    {
                        "symbol": "BIL",
                        "quantity": "1",
                        "average_buy_price": "91.00",
                        "last_trade_price": "91.00",
                        "sleeve": "cash_parking",
                    },
                    {
                        "symbol": "VOO",
                        "quantity": "0.5",
                        "average_buy_price": "500.00",
                        "last_trade_price": "510.00",
                        "sleeve": "long_term",
                    },
                    # Experimental counts toward risk & experimental value, NOT active positions
                    {
                        "symbol": "PLTR",
                        "quantity": "1",
                        "average_buy_price": "50.00",
                        "last_trade_price": "55.00",
                        "sleeve": "Experimental",
                        "risk_usd": 10.0,
                    },
                ],
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        state = conn.build_account_state()

        # NVDA unlabelled fallback risk = max(cost=390, value=400) = 400.0
        # AMD unlabelled risk = 20.0; PLTR experimental risk = 10.0 -> total 430.0
        assert state.open_active_positions == 2
        assert state.open_active_risk_usd == 430.0
        assert state.open_experimental_value_usd == 55.0

        # Confirm PolicyEngine blocks a new order against the $400 cap
        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO"),
            state,
            {"symbol": "NVO", "side": "buy", "amount": 100.0},
            dry_run=False,
        )
        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert result.policy_decision is not None
        assert "account_active_risk_cap" in result.policy_decision.violation_rules

    @pytest.mark.parametrize(
        "key,bad_account",
        [
            ("account_nickname", "AI-informed"),
            ("account_name", "Individual"),
            ("account_nickname", "Roth IRA"),
        ],
    )
    def test_one_account_guard_blocks_non_mcp_account_zero_mcp_calls(
        self, key: str, bad_account: str
    ) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
                "place_equity_order": {"id": "should-never-happen"},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        result = conn.execute_order(
            _valid_equity_intent(ticker="NVO", side="buy"),
            _healthy_account(),
            {"symbol": "NVO", "side": "buy", "amount": 150.0, key: bad_account},
            dry_run=False,
        )

        assert result.allowed is False
        assert result.status == "rejected_policy"
        assert "MCP" in (result.error or "")
        assert transport.calls == []

    @pytest.mark.parametrize(
        "extra_params",
        [
            {"account_nickname": "MCP"},
            {"account_name": " mcp "},
            {"account_nickname": ""},
            {"account_name": None},
        ],
    )
    def test_one_account_guard_allows_mcp_or_empty_account(
        self, extra_params: dict[str, Any]
    ) -> None:
        transport = MockMCPTransport(
            {
                "get_recent_orders": [],
                "review_equity_order": {"ok": True},
            }
        )
        conn = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        params = {"symbol": "NVO", "side": "buy", "amount": 150.0, **extra_params}
        result = conn.execute_order(_valid_equity_intent(), _healthy_account(), params)

        assert result.allowed is True
        assert result.status == "dry_run_reviewed"
        assert transport.called_tools == ["get_recent_orders", "review_equity_order"]

    @pytest.mark.parametrize(
        "bad_timeout",
        [float("nan"), float("inf"), float("-inf"), 0, -1.5, False, True],
    )
    def test_jsonrpc_transport_rejects_non_finite_or_non_positive_timeout(
        self, bad_timeout: Any
    ) -> None:
        with pytest.raises(MCPTransportError, match="timeout_seconds"):
            JsonRpcMCPTransport(
                endpoint=DEFAULT_ROBINHOOD_MCP_URL,
                timeout_seconds=bad_timeout,
            )
