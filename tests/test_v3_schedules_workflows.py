"""Focused tests for v3 Slice 7A: daily_ic_origination, twice_weekly_report ic_memory, and compat."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from src.council_store import CouncilStore
from src.deliberation.providers import ProviderCallResult
from workflows._neuros_compat import ApprovalRejected
from workflows.daily_ic_origination import run_daily_ic_origination
from workflows.twice_weekly_report import run_twice_weekly_report

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubResearchConnector:
    """Deterministic read-only research connector stub (zero network I/O)."""

    def get_financials(self, symbol: str, period: str = "quarterly", limit: int = 4) -> dict[str, Any]:
        return {
            "financials": [
                {
                    "period": "2026-Q3",
                    "revenue": 25_000_000_000,
                    "net_income": 6_000_000_000,
                    "free_cash_flow": 5_200_000_000,
                    "total_debt": 4_000_000_000,
                    "cash": 12_000_000_000,
                }
            ]
        }

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]:
        return {
            "market_cap": 180_000_000_000,
            "pe_ratio": 24.5,
            "debt_to_equity": 0.35,
            "sector": "Healthcare",
        }

    def get_sec_filing_index(self, symbol: str, form_types: Any = None, limit: int = 5) -> list[dict[str, Any]]:
        return [{"form": "10-Q", "filing_date": "2026-11-05", "accession_number": "0001-26-0001"}]

    def get_sec_filing_facts(self, symbol: str, concept: str | None = None) -> dict[str, Any]:
        return {"concept": concept or "Revenues", "value": 25_000_000_000}

    def get_earnings_calendar(self, symbols: Any = None, start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
        return [{"symbol": "NVO", "date": "2027-02-05", "eps_estimate": 0.92}]

    def get_earnings_results(self, symbol: str, limit: int = 4) -> list[dict[str, Any]]:
        return [{"period": "2026-Q3", "eps_actual": 0.95, "eps_estimate": 0.90}]

    def get_equity_historicals(self, symbol: str, interval: str = "day", span: str = "3month") -> list[dict[str, Any]]:
        return [
            {"date": "2026-12-01", "open": 40.0, "high": 41.0, "low": 39.5, "close": 40.5, "volume": 1_200_000},
            {"date": "2026-12-18", "open": 41.2, "high": 42.5, "low": 41.0, "close": 42.1, "volume": 1_500_000},
        ]

    def get_index_historicals(self, symbol: str = "SPY", interval: str = "day", span: str = "3month") -> list[dict[str, Any]]:
        return [{"date": "2026-12-18", "close": 595.0, "volume": 50_000_000}]

    def get_equity_quotes(self, symbols: Any) -> list[dict[str, Any]]:
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        return [{"symbol": s, "last_trade_price": 42.1, "bid_price": 42.05, "ask_price": 42.15} for s in syms]

    def get_option_chains(self, symbol: str, **_: Any) -> list[dict[str, Any]]:
        return [
            {
                "symbol": symbol,
                "expiration_date": "2027-02-19",
                "strike_price": 45.0,
                "type": "call",
                "bid_price": 1.80,
                "ask_price": 1.90,
                "open_interest": 450,
            }
        ]

    def run_scan(self, **_: Any) -> list[dict[str, Any]]:
        return [{"symbol": "NVO", "score": 0.91}]

    def get_politician_trades(self, symbol: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        return [{"symbol": symbol or "NVO", "transaction_type": "purchase", "transaction_date": "2026-11-20"}]


class _StubProviderRunner:
    """Deterministic CLIProviderRunner stand-in returning valid InvestmentMemo JSON."""

    providers = ("gemini", "codex", "claude")

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def invoke(
        self,
        provider: str,
        prompt: str,
        *,
        parser: Any = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        self.calls.append((provider, prompt))
        payload = {
            "memo_kind": "trade_pick",
            "version_num": 1,
            "desk_id": "fundamental_balance_sheet",
            "title": f"Long NVO Catalyst Swing ({provider})",
            "symbol": "NVO",
            "thesis": "Strong Q3 revenue and FCF growth with upcoming CagriSema catalyst.",
            "evidence": {
                "revenue_b": 25.0,
                "fcf_b": 5.2,
                "pe_ratio": 24.5,
            },
            "trade_params": {
                "action": "buy",
                "asset_type": "equity",
                "sleeve": "Swing",
                "quantity": 3,
                "risk_usd": 25.0,
                "notional_usd": 120.0,
                "entry_price": 42.10,
                "stop_price": 39.00,
                "target_price": 49.00,
                "horizon_days": 30,
            },
            "bear_case": "FDA delay or clinical readout miss could break the $39.00 stop.",
            "citations": [
                {
                    "tool": "get_financials",
                    "symbol": "NVO",
                    "summary": "Q3 revenue $25B, FCF $5.2B",
                    "key_metrics": {"revenue": 25_000_000_000},
                }
            ],
        }
        raw = json.dumps(payload)
        parsed = parser(raw) if parser is not None else payload
        return ProviderCallResult(
            agent_name=provider,
            ok=True,
            parsed_payload=parsed,
            raw_output=raw,
            error=None,
            duration_ms=12.0,
        )


class TestDailyICOriginationWorkflow:
    def test_originates_threads_and_persists_to_council_store(self, tmp_path: Path):
        store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'ic_orig.sqlite'}")
        store.init_schema()
        try:
            store.save_ic_memory(
                outcome="LESSON",
                summary="Avoid chasing low-liquidity biotech names before earnings.",
                symbol="NVO",
                lessons=["Require >= $10M ADV and tight bid-ask spreads."],
                tags=["lesson"],
            )
            runner = _StubProviderRunner()
            connector = _StubResearchConnector()

            rec = run_daily_ic_origination(
                run_date="2026-12-21",
                data_json_path=str(REPO_ROOT / "data.json"),
                symbols=["NVO"],
                desks=["fundamental_balance_sheet", "quant_technicals"],
                connector=connector,
                store=store,
                runner=runner,
                seed="slice-7a-test",
            )

            assert rec["kind"] == "ic-origination"
            assert rec["metadata"]["mode"] == "v3_ic"
            assert rec["metadata"]["thread_count"] == 2
            assert rec["metadata"]["failed_desk_count"] == 0
            assert rec["metadata"]["ic_memory_count"] == 1

            content = rec["content"]
            assert len(content["threads"]) == 2
            assert len(content["thread_ids"]) == 2
            assert len(runner.calls) == 2

            persisted = store.list_threads(status="OPEN")
            assert len(persisted) == 2
            detail = store.get_thread_detail(content["thread_ids"][0])
            assert detail is not None
            assert detail["symbol"] == "NVO"
            assert len(detail["revisions"]) == 1
            assert detail["revisions"][0]["version_num"] == 1
            assert len(detail["citations"]) >= 1
            assert len(detail["desk_runs"]) == 1
        finally:
            store.close()

    def test_offline_mode_returns_clean_artifact_without_external_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("NEUROS_OFFLINE", "1")
        store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'ic_offline.sqlite'}")
        store.init_schema()
        try:
            rec = run_daily_ic_origination(
                run_date="2026-12-21",
                data_json_path=str(REPO_ROOT / "data.json"),
                store=store,
            )
            assert rec["kind"] == "ic-origination"
            assert rec["metadata"]["mode"] == "offline"
            assert rec["content"]["threads"] == []
            assert rec["content"]["failed_desks"] == []
        finally:
            store.close()

    def test_run_py_cli_daily_ic_origination_offline(self):
        env = os.environ.copy()
        env["NEUROS_OFFLINE"] = "1"
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "run.py"),
                "daily-ic-origination",
                "--date",
                "2026-12-21",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["kind"] == "ic-origination"
        assert payload["metadata"]["mode"] == "offline"


class TestTwiceWeeklyReportICMemoryUpdate:
    def test_appends_closed_trades_and_killed_threads_idempotently(self, tmp_path: Path):
        store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'twr_memory.sqlite'}")
        store.init_schema()
        try:
            # Seed a KILLED research thread with peer REJECT rationale & gaps
            tid = store.create_thread(
                title="Short-DTE Earnings Straddle",
                originating_desk="macro_catalyst",
                memo_kind="strategy",
                symbol="AAPL",
                status="KILLED",
                current_round=2,
            )
            rev_id = store.save_memo_revision(
                tid,
                version_num=1,
                desk_id="macro_catalyst",
                thesis="Capture post-earnings IV crush.",
                memo_kind="strategy",
            )
            store.save_thread_reply(
                tid,
                round_num=2,
                desk_id="risk_red_team",
                verdict="REJECT",
                revision_id=rev_id,
                confidence=0.9,
                rationale="Violates 21-DTE minimum and has uncapped tail gap risk.",
                gaps=["Must comply with 21-DTE minimum on long options."],
            )

            rec1 = run_twice_weekly_report(
                run_date="2026-12-21",
                fills_csv_path=str(REPO_ROOT / "journal" / "fills.csv"),
                data_json_path=str(REPO_ROOT / "data.json"),
                store=store,
            )

            # Existing report schema & behavior preserved
            assert rec1["kind"] == "report"
            assert rec1["content"]["status"] == "approved"
            output = rec1["content"]["output"]
            assert output["date"] == "2026-12-21"
            assert isinstance(output["strategies"], dict)
            assert output["narrative"]

            # Post-mortem ic_memory entries written (4 closed trades in journal/fills.csv + 1 killed thread)
            mem_meta = rec1["metadata"]["ic_memory_update"]
            assert mem_meta["enabled"] is True
            assert mem_meta["closed_trades_saved"] == 4
            assert mem_meta["killed_threads_saved"] == 1
            assert mem_meta["saved_count"] == 5
            assert mem_meta["skipped_duplicates"] == 0

            wins = store.query_ic_memory(outcome="WIN")
            losses = store.query_ic_memory(outcome="LOSS")
            killed = store.query_ic_memory(outcome="KILLED", thread_id=tid)
            assert len(wins) == 2  # CASY (+4.72), HEI (+0.86)
            assert len(losses) == 2  # AZO (-2.51), ACN (-8.37)
            assert len(killed) == 1
            assert "21-DTE minimum" in " ".join(killed[0]["lessons"])

            # Second run is idempotent — skips all 5 duplicates
            rec2 = run_twice_weekly_report(
                run_date="2026-12-21",
                fills_csv_path=str(REPO_ROOT / "journal" / "fills.csv"),
                data_json_path=str(REPO_ROOT / "data.json"),
                store=store,
            )
            mem_meta2 = rec2["metadata"]["ic_memory_update"]
            assert mem_meta2["enabled"] is True
            assert mem_meta2["saved_count"] == 0
            assert mem_meta2["skipped_duplicates"] == 5
            assert len(store.query_ic_memory(limit=50)) == 5
        finally:
            store.close()


class TestNeurosCompatApprovalRejected:
    def test_approval_rejected_fallback_carries_issue_id(self):
        exc = ApprovalRejected("waiting on human", paperclip_issue_id="NEU-197")
        assert isinstance(exc, Exception)
        assert exc.paperclip_issue_id == "NEU-197"
        assert "waiting on human" in str(exc)
