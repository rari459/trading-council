"""Unit tests for Trading Council v2 workflow wiring and live portfolio sync (NEU-154).

Verifies (with 100% mocked MCP transport and mocked CLI providers — zero live
brokerage writes):
  1. daily-council-pass runs 3-round deliberation, persists all records to
     SQLite CouncilStore, and executes consensus+policy-approved orders in
     dry-run mode (review_*_order called; place_*_order NEVER called).
  2. daily-council-pass preserves backward-compatible offline mode when
     deliberate=False.
  3. Live portfolio sync helper (load_portfolio_snapshot) refreshes account
     and positions from RobinhoodMCPConnector while preserving data.json
     annotations and falling back cleanly when disabled or offline.
  4. Live portfolio sync updates snapshots for reconciliation_audit,
     exit_coverage_check, and twice_weekly_report when live_sync=True.
  5. run.py CLI supports --live-sync, --execute, --db-url (env/SQLite fallback),
     deliberate, and serve-ui.
  6. src/ maintains strict domain isolation (zero neuros imports).
"""

from __future__ import annotations

import ast
import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

import run as run_cli
from src.connectors.portfolio_sync import (
    build_account_state_from_snapshot,
    load_portfolio_snapshot,
    proposal_to_order_params,
)
from src.connectors.robinhood_mcp import (
    MCPTransportError,
    RobinhoodMCPConnector,
)
from src.council_store import CouncilStore
from src.deliberation.engine import DeliberationEngine
from src.deliberation.providers import (
    CritiqueVote,
    ProviderCallResult,
    TradeProposal,
)
from workflows.daily_council_pass import (
    DEFAULT_SQLITE_DB_URL as WORKFLOW_DEFAULT_SQLITE_DB_URL,
    resolve_db_url as workflow_resolve_db_url,
    run_daily_council_pass,
)
from workflows.exit_coverage_check import run_exit_coverage_check
from workflows.reconciliation_audit import run_reconciliation_audit
from workflows.twice_weekly_report import run_twice_weekly_report

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Test doubles (zero live network or brokerage calls)
# ---------------------------------------------------------------------------


class FakeMCPTransport:
    """In-memory MCPTransport recording all tool calls for safety assertions."""

    def __init__(
        self,
        *,
        account: dict[str, Any] | None = None,
        positions: list[dict[str, Any]] | None = None,
        recent_orders: list[dict[str, Any]] | None = None,
        review_response: dict[str, Any] | None = None,
        fail_on: set[str] | None = None,
    ) -> None:
        self.account = account or {
            "equity": 1050.0,
            "buying_power": 500.0,
            "cash": 500.0,
            "account_nickname": "MCP",
        }
        self.positions = positions if positions is not None else []
        self.recent_orders = recent_orders if recent_orders is not None else []
        self.review_response = review_response or {"status": "ok", "estimated_cost": 150.0}
        self.fail_on = set(fail_on or ())
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        self.calls.append((tool_name, args))
        if tool_name in self.fail_on:
            raise MCPTransportError(f"Simulated transport failure on {tool_name}")
        if tool_name == RobinhoodMCPConnector.TOOL_GET_ACCOUNT:
            return dict(self.account)
        if tool_name == RobinhoodMCPConnector.TOOL_GET_POSITIONS:
            return {"positions": [dict(p) for p in self.positions]}
        if tool_name == RobinhoodMCPConnector.TOOL_GET_RECENT_ORDERS:
            return {"orders": [dict(o) for o in self.recent_orders]}
        if tool_name in (
            RobinhoodMCPConnector.TOOL_REVIEW_EQUITY_ORDER,
            RobinhoodMCPConnector.TOOL_REVIEW_OPTION_ORDER,
        ):
            return dict(self.review_response)
        if tool_name in (
            RobinhoodMCPConnector.TOOL_PLACE_EQUITY_ORDER,
            RobinhoodMCPConnector.TOOL_PLACE_OPTION_ORDER,
        ):
            raise AssertionError(
                f"SAFETY VIOLATION: {tool_name} must NEVER be called in unit tests!"
            )
        raise MCPTransportError(f"Unexpected tool call: {tool_name}")


class FakeDeliberationProviders:
    """Deterministic 3-agent provider double for DeliberationEngine tests."""

    providers = ("gemini", "codex", "claude")

    def __init__(
        self,
        pitches_by_agent: dict[str, list[TradeProposal]],
        votes_by_agent: dict[str, list[tuple[str, str, float, str]]],
    ) -> None:
        self._pitches = pitches_by_agent
        self._votes = votes_by_agent

    def run_pitch(
        self,
        agent_name: str,
        snapshot: Mapping[str, Any],
        *,
        max_proposals: int = 3,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        props = list(self._pitches.get(agent_name, []))[:max_proposals]
        return ProviderCallResult(
            agent_name=agent_name,
            ok=True,
            parsed_payload=props,
            raw_output="[]",
            error=None,
            duration_ms=1.0,
        )

    def run_critique(
        self,
        voter_agent: str,
        proposals: Sequence[TradeProposal | Mapping[str, Any]]
        | Mapping[str, TradeProposal | Mapping[str, Any]],
        *,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        assert isinstance(proposals, Mapping)
        # Map ticker -> proposal_id so tests can specify votes by ticker
        ticker_to_pid = {
            prop.ticker: pid for pid, prop in proposals.items() if isinstance(prop, TradeProposal)
        }
        votes: list[CritiqueVote] = []
        for ticker, verdict, confidence, rationale in self._votes.get(voter_agent, []):
            pid = ticker_to_pid.get(ticker)
            if pid is None:
                continue
            votes.append(
                CritiqueVote(
                    voter_agent=voter_agent,
                    proposal_id=pid,
                    verdict=verdict,
                    confidence=confidence,
                    critique=rationale,
                    rationale=rationale,
                )
            )
        return ProviderCallResult(
            agent_name=voter_agent,
            ok=True,
            parsed_payload=votes,
            raw_output="[]",
            error=None,
            duration_ms=1.0,
        )


def _write_data_json(tmp_dir: Path, payload: dict[str, Any]) -> Path:
    path = tmp_dir / "data.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_fills_csv(tmp_dir: Path, rows: list[dict[str, str]] | None = None) -> Path:
    path = tmp_dir / "fills.csv"
    fieldnames = [
        "date",
        "time_et",
        "agent",
        "ticker",
        "side",
        "quantity",
        "price",
        "amount_usd",
        "strategy",
        "issue",
        "note",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows or []:
            writer.writerow(row)
    return path


def _write_review_log(tmp_dir: Path) -> Path:
    path = tmp_dir / "review-log.csv"
    fieldnames = ["date", "area", "owner", "finding", "cause", "fix", "status", "evidence"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
    return path


# ---------------------------------------------------------------------------
# 1. Domain Isolation
# ---------------------------------------------------------------------------


class TestDomainIsolation(unittest.TestCase):
    def test_src_has_zero_neuros_imports(self) -> None:
        src_dir = REPO_ROOT / "src"
        py_files = list(src_dir.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 1)
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("neuros"),
                            f"{path} imports neuros: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod.startswith("neuros"),
                        f"{path} imports from neuros: {mod}",
                    )


# ---------------------------------------------------------------------------
# 2. Portfolio Sync Helper
# ---------------------------------------------------------------------------


class TestPortfolioSyncHelper(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_path = _write_data_json(
            self.tmp,
            {
                "account": {"equity": 950.0, "cash": 400.0},
                "positions": [
                    {
                        "ticker": "NVO",
                        "shares": 5,
                        "price": 42.0,
                        "value": 210.0,
                        "cost": 200.0,
                        "sleeve": "Swing",
                        "strategy": "S1",
                        "plan": "Stop: close <= $38.00",
                    }
                ],
                "closed": [],
                "trades": [],
                "strategies": [{"id": "S1", "status": "Live"}],
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_offline_mode_reads_data_json_without_mcp_calls(self) -> None:
        transport = FakeMCPTransport()
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        snap = load_portfolio_snapshot(self.data_path, live_sync=False, connector=connector)

        self.assertEqual(transport.calls, [])
        self.assertFalse(snap["sync_meta"]["live_synced"])
        self.assertEqual(snap["account"]["equity"], 950.0)
        self.assertEqual(snap["positions"][0]["price"], 42.0)

    def test_live_sync_refreshes_prices_and_preserves_metadata(self) -> None:
        transport = FakeMCPTransport(
            account={"equity": 1025.5, "buying_power": 510.0, "cash": 510.0, "account_nickname": "MCP"},
            positions=[
                {"symbol": "NVO", "quantity": 5, "last_trade_price": 37.5, "average_buy_price": 40.0}
            ],
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        snap = load_portfolio_snapshot(self.data_path, live_sync=True, connector=connector)

        self.assertTrue(snap["sync_meta"]["live_synced"])
        self.assertEqual(snap["sync_meta"]["source"], "robinhood_mcp")
        self.assertEqual(snap["account"]["equity"], 1025.5)
        self.assertEqual(len(snap["positions"]), 1)
        pos = snap["positions"][0]
        self.assertEqual(pos["ticker"], "NVO")
        self.assertEqual(pos["price"], 37.5)
        # Preserved from data.json!
        self.assertEqual(pos["sleeve"], "Swing")
        self.assertEqual(pos["strategy"], "S1")
        self.assertEqual(pos["plan"], "Stop: close <= $38.00")

        acct_state = build_account_state_from_snapshot(snap)
        self.assertEqual(acct_state.equity_usd, 1025.5)
        self.assertEqual(acct_state.open_active_positions, 1)

    def test_live_sync_falls_back_gracefully_on_transport_error(self) -> None:
        transport = FakeMCPTransport(fail_on={RobinhoodMCPConnector.TOOL_GET_ACCOUNT})
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        snap = load_portfolio_snapshot(self.data_path, live_sync=True, connector=connector)

        self.assertFalse(snap["sync_meta"]["live_synced"])
        self.assertEqual(snap["sync_meta"]["source"], "data.json")
        self.assertIn("Simulated transport failure", snap["sync_meta"]["error"])
        self.assertEqual(snap["account"]["equity"], 950.0)

    def test_live_sync_fails_closed_when_data_json_missing_and_mcp_fails(self) -> None:
        missing_path = self.tmp / "nonexistent-data.json"
        transport = FakeMCPTransport(fail_on={RobinhoodMCPConnector.TOOL_GET_ACCOUNT})
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        with self.assertRaises(MCPTransportError):
            load_portfolio_snapshot(
                missing_path,
                live_sync=True,
                connector=connector,
                fallback_on_error=True,
            )

    def test_load_portfolio_snapshot_handles_explicit_null_lists(self) -> None:
        null_path = _write_data_json(
            self.tmp,
            {
                "account": None,
                "positions": None,
                "closed": None,
                "trades": None,
                "strategies": None,
            },
        )
        snap = load_portfolio_snapshot(null_path, live_sync=False)
        self.assertEqual(snap["account"], {})
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["closed"], [])
        self.assertEqual(snap["trades"], [])
        self.assertEqual(snap["strategies"], [])


# ---------------------------------------------------------------------------
# 3. Daily Council Pass — 3-Round Deliberation, Persistence & Dry-Run Execution
# ---------------------------------------------------------------------------


class TestDailyCouncilPassV2Wiring(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_path = _write_data_json(
            self.tmp,
            {
                "account": {"equity": 1000.0, "cash": 800.0},
                "positions": [],
                "closed": [],
                "trades": [],
                "strategies": [{"id": "S1", "status": "Live"}],
            },
        )
        self.store = CouncilStore(":memory:")
        self.store.init_schema()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_daily_council_pass_deliberates_persists_and_dry_run_executes(self) -> None:
        approved_prop = TradeProposal(
            agent_name="gemini",
            ticker="NVDA",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=150.0,
            risk_usd=30.0,
            entry_price=125.0,
            stop_price=100.0,
            target_price=160.0,
            thesis="Strong AI infrastructure momentum with tight risk.",
            horizon="2-4 weeks",
        )
        banned_prop = TradeProposal(
            agent_name="codex",
            ticker="GOOGL",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=100.0,
            risk_usd=20.0,
            entry_price=190.0,
            stop_price=170.0,
            target_price=220.0,
            thesis="Should be blocked by PolicyEngine GOOGL ban.",
            horizon="2-4 weeks",
        )

        providers = FakeDeliberationProviders(
            pitches_by_agent={
                "gemini": [approved_prop],
                "codex": [banned_prop],
                "claude": [],
            },
            votes_by_agent={
                "gemini": [("GOOGL", "APPROVE", 0.9, "Consensus passes but policy must block")],
                "codex": [("NVDA", "APPROVE", 0.85, "Clean R:R setup")],
                "claude": [
                    ("NVDA", "APPROVE", 0.8, "Solid risk/reward"),
                    ("GOOGL", "REJECT", 0.95, "Banned ticker"),
                ],
            },
        )
        engine = DeliberationEngine(providers=providers, store=self.store)

        transport = FakeMCPTransport(
            account={"equity": 1050.0, "buying_power": 700.0, "cash": 700.0, "account_nickname": "MCP"},
            positions=[],
            recent_orders=[],
            review_response={"status": "ok", "order_preview_id": "rev-123"},
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(self.data_path),
            deliberate=True,
            live_sync=True,
            execute_live=False,  # explicit dry-run
            connector=connector,
            store=self.store,
            engine=engine,
        )

        content = rec["content"]
        self.assertEqual(content["date"], "2026-12-30")
        self.assertTrue(content["dry_run"])
        self.assertTrue(content["live_synced"])
        session_id = content["session_id"]
        self.assertTrue(session_id)

        # Verify only NVDA was executed (GOOGL blocked by PolicyEngine)
        self.assertEqual(len(content["executions"]), 1)
        exec_item = content["executions"][0]
        self.assertEqual(exec_item["ticker"], "NVDA")
        self.assertEqual(exec_item["status"], "dry_run_reviewed")
        self.assertTrue(exec_item["dry_run"])
        self.assertTrue(exec_item["allowed"])

        # Verify MCP transport calls: review_equity_order called, place_* NEVER called
        called_tools = [name for name, _ in transport.calls]
        self.assertIn(RobinhoodMCPConnector.TOOL_GET_ACCOUNT, called_tools)
        self.assertIn(RobinhoodMCPConnector.TOOL_GET_POSITIONS, called_tools)
        self.assertIn(RobinhoodMCPConnector.TOOL_GET_RECENT_ORDERS, called_tools)
        self.assertIn(RobinhoodMCPConnector.TOOL_REVIEW_EQUITY_ORDER, called_tools)
        self.assertNotIn(RobinhoodMCPConnector.TOOL_PLACE_EQUITY_ORDER, called_tools)
        self.assertNotIn(RobinhoodMCPConnector.TOOL_PLACE_OPTION_ORDER, called_tools)

        # Verify CouncilStore persistence (session, proposals, critiques, votes, verdicts, executions)
        detail = self.store.get_session_detail(session_id)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(len(detail["proposals"]), 2)
        by_ticker = {p["ticker"]: p for p in detail["proposals"]}
        self.assertIn("NVDA", by_ticker)
        self.assertIn("GOOGL", by_ticker)

        nvda = by_ticker["NVDA"]
        googl = by_ticker["GOOGL"]
        self.assertGreaterEqual(len(nvda["votes"]) + len(googl["votes"]), 3)
        self.assertIsNotNone(nvda["policy_verdict"])
        self.assertTrue(nvda["policy_verdict"]["allowed"])
        self.assertIsNotNone(googl["policy_verdict"])
        self.assertFalse(googl["policy_verdict"]["allowed"])

        self.assertEqual(len(nvda["execution_records"]), 1)
        self.assertEqual(nvda["execution_records"][0]["ticker"], "NVDA")
        self.assertEqual(nvda["execution_records"][0]["status"], "dry_run_reviewed")
        self.assertTrue(nvda["execution_records"][0]["dry_run"])
        self.assertEqual(googl["execution_records"], [])

    def test_daily_council_pass_deliberates_without_connector_records_dry_run_no_connector(
        self,
    ) -> None:
        approved_prop = TradeProposal(
            agent_name="gemini",
            ticker="NVDA",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=150.0,
            risk_usd=30.0,
            entry_price=125.0,
            stop_price=100.0,
            target_price=160.0,
            thesis="Strong AI infrastructure momentum with tight risk.",
            horizon="2-4 weeks",
        )
        providers = FakeDeliberationProviders(
            pitches_by_agent={"gemini": [approved_prop], "codex": [], "claude": []},
            votes_by_agent={
                "gemini": [],
                "codex": [("NVDA", "APPROVE", 0.85, "Clean R:R setup")],
                "claude": [("NVDA", "APPROVE", 0.8, "Solid risk/reward")],
            },
        )
        engine = DeliberationEngine(providers=providers, store=self.store)

        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(self.data_path),
            deliberate=True,
            live_sync=False,
            execute_live=False,
            connector=None,
            store=self.store,
            engine=engine,
        )

        content = rec["content"]
        self.assertTrue(content["dry_run"])
        self.assertFalse(content["live_synced"])
        self.assertEqual(len(content["executions"]), 1)
        exec_item = content["executions"][0]
        self.assertEqual(exec_item["ticker"], "NVDA")
        self.assertEqual(exec_item["status"], "dry_run_no_connector")
        self.assertTrue(exec_item["dry_run"])
        self.assertTrue(exec_item["allowed"])
        self.assertIsNone(exec_item["error"])

        detail = self.store.get_session_detail(content["session_id"])
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(len(detail["proposals"]), 1)
        exec_records = detail["proposals"][0]["execution_records"]
        self.assertEqual(len(exec_records), 1)
        self.assertEqual(exec_records[0]["status"], "dry_run_no_connector")
        self.assertTrue(exec_records[0]["dry_run"])

    def test_daily_council_pass_offline_default_is_backward_compatible(self) -> None:
        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(self.data_path),
        )
        content = rec["content"]
        self.assertEqual(content["date"], "2026-12-30")
        self.assertEqual(content["positions_reviewed"], 0)
        self.assertEqual(content["action_items"], [])
        self.assertIn("Daily council pass 2026-12-30", content["summary"])

    def test_proposal_to_order_params_sets_mcp_account(self) -> None:
        prop = TradeProposal(
            agent_name="claude",
            ticker="MSFT",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=100.0,
            risk_usd=25.0,
            entry_price=410.0,
            stop_price=390.0,
            target_price=450.0,
            thesis="Test",
            horizon="2 weeks",
        )
        params = proposal_to_order_params(prop)
        self.assertEqual(params["symbol"], "MSFT")
        self.assertEqual(params["side"], "buy")
        self.assertEqual(params["account_nickname"], "MCP")
        self.assertEqual(params["order_type"], "limit")
        self.assertEqual(params["limit_price"], 410.0)


# ---------------------------------------------------------------------------
# 4. Live Portfolio Sync Wired into Reconciliation, Exit Coverage & Report
# ---------------------------------------------------------------------------


class TestWorkflowsLivePortfolioSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_path = _write_data_json(
            self.tmp,
            {
                "account": {"equity": 950.0, "cash": 500.0},
                "positions": [
                    {
                        "ticker": "NVO",
                        "shares": 5,
                        "price": 42.0,
                        "value": 210.0,
                        "cost": 200.0,
                        "sleeve": "Swing",
                        "strategy": "S1",
                        "plan": "Stop: close <= $38.00",
                    }
                ],
                "closed": [],
                "trades": [],
                "strategies": [{"id": "S1", "status": "Live"}],
            },
        )
        self.fills_path = _write_fills_csv(
            self.tmp,
            rows=[
                {
                    "date": "2026-12-20",
                    "time_et": "10:00",
                    "agent": "Claude",
                    "ticker": "NVO",
                    "side": "buy",
                    "quantity": "5",
                    "price": "40.00",
                    "amount_usd": "200.00",
                    "strategy": "S1",
                    "issue": "#1",
                    "note": "Entry",
                }
            ],
        )
        self.review_log_path = _write_review_log(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reconciliation_audit_uses_live_sync_when_enabled(self) -> None:
        # Live MCP returns NVO + equity $1010 (clean reconciliation)
        transport = FakeMCPTransport(
            account={"equity": 1010.0, "buying_power": 500.0, "cash": 500.0, "account_nickname": "MCP"},
            positions=[
                {"symbol": "NVO", "quantity": 5, "last_trade_price": 44.0, "average_buy_price": 40.0}
            ],
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        rec = run_reconciliation_audit(
            data_json_path=str(self.data_path),
            fills_csv_path=str(self.fills_path),
            review_log_path=str(self.review_log_path),
            live_sync=True,
            connector=connector,
        )
        content = rec["content"]
        self.assertTrue(content["live_synced"])
        self.assertTrue(content["reconcile"]["clean"])
        self.assertEqual(content["reconcile"]["positions_checked"], 1)
        self.assertFalse(content["needs_escalation"])

    def test_exit_coverage_check_detects_live_stop_breach_and_kill_switch(self) -> None:
        # Offline data.json has NVO at $42 (above $38 stop) and equity $950 (normal).
        offline_rec = run_exit_coverage_check(
            data_json_path=str(self.data_path),
            live_sync=False,
        )
        self.assertFalse(offline_rec["content"]["live_synced"])
        self.assertEqual(offline_rec["content"]["alert_count"], 0)
        self.assertEqual(offline_rec["content"]["kill_switch"]["kill_switch_level"], "normal")

        # Live MCP drops NVO to $37.00 (below $38 stop) and equity to $720 (half_size kill switch).
        transport = FakeMCPTransport(
            account={"equity": 720.0, "buying_power": 300.0, "cash": 300.0, "account_nickname": "MCP"},
            positions=[
                {"symbol": "NVO", "quantity": 5, "last_trade_price": 37.0, "average_buy_price": 40.0}
            ],
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        live_rec = run_exit_coverage_check(
            data_json_path=str(self.data_path),
            live_sync=True,
            connector=connector,
        )
        content = live_rec["content"]
        self.assertTrue(content["live_synced"])
        self.assertEqual(content["alert_count"], 1)
        self.assertEqual(content["stop_alerts"][0]["ticker"], "NVO")
        self.assertEqual(content["stop_alerts"][0]["current_price"], 37.0)
        self.assertEqual(content["kill_switch"]["kill_switch_level"], "half_size")
        self.assertTrue(content["needs_attention"])

    def test_twice_weekly_report_uses_live_sync_when_enabled(self) -> None:
        transport = FakeMCPTransport(
            account={"equity": 1080.0, "buying_power": 600.0, "cash": 600.0, "account_nickname": "MCP"},
            positions=[
                {"symbol": "NVO", "quantity": 5, "last_trade_price": 45.0, "average_buy_price": 40.0}
            ],
        )
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)

        rec = run_twice_weekly_report(
            run_date="2026-12-30",
            fills_csv_path=str(self.fills_path),
            data_json_path=str(self.data_path),
            live_sync=True,
            connector=connector,
        )
        self.assertTrue(rec["metadata"]["live_synced"])
        self.assertEqual(rec["metadata"]["account_equity"], 1080.0)
        self.assertEqual(rec["metadata"]["position_count"], 1)
        self.assertEqual(rec["content"]["status"], "approved")
        self.assertIn("S1", rec["content"]["output"]["strategies"])


# ---------------------------------------------------------------------------
# 5. run.py CLI flags and subcommands
# ---------------------------------------------------------------------------


class TestRunPyCLI(unittest.TestCase):
    def test_resolve_db_url_precedence(self) -> None:
        self.assertIs(run_cli.resolve_db_url, workflow_resolve_db_url)
        self.assertEqual(run_cli.DEFAULT_SQLITE_DB_URL, WORKFLOW_DEFAULT_SQLITE_DB_URL)

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(run_cli.resolve_db_url(), run_cli.DEFAULT_SQLITE_DB_URL)
            self.assertEqual(
                run_cli.resolve_db_url("sqlite:///:memory:"),
                "sqlite:///:memory:",
            )

        with mock.patch.dict(
            os.environ,
            {"DATABASE_URL": "postgresql://db/council"},
            clear=True,
        ):
            self.assertEqual(run_cli.resolve_db_url(), "postgresql://db/council")

        with mock.patch.dict(
            os.environ,
            {
                "NEUROS_DBOS_URL": "postgresql://neuros/council",
                "DATABASE_URL": "postgresql://db/council",
            },
            clear=True,
        ):
            self.assertEqual(run_cli.resolve_db_url(), "postgresql://neuros/council")

    def test_resolve_db_url_ignores_whitespace_only_values(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "NEUROS_DBOS_URL": "   ",
                "DATABASE_URL": "\t\n ",
                "COUNCIL_DATABASE_URL": "  postgresql://council/db  ",
            },
            clear=True,
        ):
            self.assertEqual(run_cli.resolve_db_url("   "), "postgresql://council/db")

        with mock.patch.dict(
            os.environ,
            {
                "NEUROS_DBOS_URL": "   ",
                "DATABASE_URL": "",
                "COUNCIL_DATABASE_URL": "\n",
            },
            clear=True,
        ):
            self.assertEqual(run_cli.resolve_db_url("  "), run_cli.DEFAULT_SQLITE_DB_URL)

    def test_cli_parses_v2_flags_and_subcommands(self) -> None:
        parser = run_cli.build_parser()

        args_pass = parser.parse_args(
            [
                "daily-council-pass",
                "--date",
                "2026-12-30",
                "--deliberate",
                "--live-sync",
                "--db-url",
                "sqlite:///:memory:",
            ]
        )
        self.assertEqual(args_pass.command, "daily-council-pass")
        self.assertTrue(args_pass.deliberate)
        self.assertTrue(args_pass.live_sync)
        self.assertFalse(args_pass.execute)
        self.assertEqual(args_pass.db_url, "sqlite:///:memory:")

        args_delib = parser.parse_args(["deliberate", "--live-sync", "--execute"])
        self.assertEqual(args_delib.command, "deliberate")
        self.assertTrue(args_delib.live_sync)
        self.assertTrue(args_delib.execute)

        args_ui = parser.parse_args(["serve-ui", "--port", "33107"])
        self.assertEqual(args_ui.command, "serve-ui")
        self.assertEqual(args_ui.port, 33107)

        args_exit = parser.parse_args(["exit-coverage-check", "--live-sync"])
        self.assertTrue(args_exit.live_sync)

        args_recon = parser.parse_args(["reconciliation-audit", "--live-sync"])
        self.assertTrue(args_recon.live_sync)

        args_report = parser.parse_args(["twice-weekly-report", "--live-sync"])
        self.assertTrue(args_report.live_sync)

    def test_cmd_serve_ui_wires_create_server_and_cleans_up(self) -> None:
        call_order: list[str] = []
        fake_store = mock.MagicMock()
        fake_store.close.side_effect = lambda: call_order.append("store.close")
        fake_coordinator = mock.MagicMock()
        fake_coordinator.wait_for_idle.side_effect = lambda timeout=5.0: call_order.append(
            f"coordinator.wait_for_idle:{timeout}"
        )
        fake_server = mock.MagicMock()
        fake_server.server_address = ("127.0.0.1", 33107)
        fake_server.store = fake_store
        fake_server.trigger_coordinator = fake_coordinator
        fake_server.server_close.side_effect = lambda: call_order.append("server.server_close")
        fake_server.serve_forever.side_effect = KeyboardInterrupt

        with mock.patch("src.web.server.create_server", return_value=fake_server) as create_mock:
            rc = run_cli.cmd_serve_ui(
                "127.0.0.1",
                33107,
                "sqlite:///:memory:",
                "data.json",
                live_sync=False,
            )

        self.assertEqual(rc, 0)
        create_mock.assert_called_once()
        _, kwargs = create_mock.call_args
        self.assertEqual(kwargs["host"], "127.0.0.1")
        self.assertEqual(kwargs["port"], 33107)
        self.assertEqual(kwargs["db_url"], "sqlite:///:memory:")
        self.assertTrue(callable(kwargs["trigger_fn"]))
        fake_server.server_close.assert_called_once()
        fake_coordinator.wait_for_idle.assert_called_once_with(timeout=5.0)
        fake_store.close.assert_called_once()
        self.assertEqual(
            call_order,
            ["server.server_close", "coordinator.wait_for_idle:5.0", "store.close"],
        )


if __name__ == "__main__":
    unittest.main()
