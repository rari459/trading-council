"""Unit tests for Trading Council v3 persistent multi-round IC thread store."""

from __future__ import annotations

from typing import Any

import pytest

from src.council_store import (
    CouncilStore,
    IC_MEMORY_OUTCOMES,
    MEMO_KINDS,
    REPLY_VERDICTS,
    THREAD_STATUSES,
)


class _FakePgCursor:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log
        self.description: list[tuple[str]] | None = None
        self._rows: list[tuple[Any, ...]] = []
        self.rowcount = 1
        self.closed = False

    def execute(self, sql: str, params: Any = None) -> None:
        self._log.append((sql, params))

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def close(self) -> None:
        self.closed = True


class _FakePgConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self.executed)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class TestV3ConstantsAndValidation:
    def test_constants_match_v3_contract(self) -> None:
        assert THREAD_STATUSES == frozenset(
            {"OPEN", "IN_REVISION", "CONSENSUS_APPROVED", "EXECUTED", "KILLED"}
        )
        assert REPLY_VERDICTS == frozenset(
            {"APPROVE", "REVISE", "REJECT", "CIO_COMMENT", "CIO_VETO"}
        )
        assert MEMO_KINDS == frozenset({"trade_pick", "strategy"})
        assert IC_MEMORY_OUTCOMES == frozenset({"WIN", "LOSS", "KILLED", "LESSON"})

    def test_strict_validation_rejects_invalid_values(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()

            with pytest.raises(ValueError, match="Invalid thread status"):
                store.create_thread("Bad status", "equity_pm", status="DRAFT")

            with pytest.raises(ValueError, match="Invalid memo kind"):
                store.create_thread("Bad kind", "equity_pm", memo_kind="macro_note")

            tid = store.create_thread("Valid thread", "equity_pm", symbol="nvda")

            with pytest.raises(ValueError, match="Invalid thread status"):
                store.update_thread_status(tid, "UNKNOWN")

            with pytest.raises(ValueError, match="Invalid thread status"):
                store.list_threads(status="BOGUS")

            with pytest.raises(ValueError, match="Invalid reply verdict"):
                store.save_thread_reply(tid, 1, "risk_desk", "ABSTAIN")

            with pytest.raises(ValueError, match="Invalid IC memory outcome"):
                store.save_ic_memory("MAYBE", "Invalid outcome")

            with pytest.raises(ValueError, match="Invalid IC memory outcome"):
                store.query_ic_memory(outcome="INVALID")


class TestV3ThreadStoreSQLite:
    def test_full_multi_round_thread_lifecycle_round_trip(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            sid = store.create_session("2026-12-30", "scheduled")

            tid = store.create_thread(
                title="NVDA post-pullback momentum long",
                originating_desk="equity_pm",
                memo_kind="trade_pick",
                symbol="nvda",
                session_id=sid,
                status="open",
                current_round=1,
                created_at="2026-12-30T14:00:00+00:00",
            )

            # Round 1: initial memo revision + citation + desk run + REVISE reply
            rev1 = store.save_memo_revision(
                tid,
                version_num=1,
                desk_id="equity_pm",
                memo_kind="trade_pick",
                thesis="NVDA reclaiming 20d EMA with strong earnings revision breadth.",
                evidence={"pe_fwd": 31.2, "rsi_14": 54.0},
                trade_params={
                    "side": "BUY",
                    "entry": 140.0,
                    "stop": 133.0,
                    "target": 156.0,
                    "notional_usd": 180.0,
                },
                bear_case="Hyperscaler capex slowdown.",
                changes_summary="Initial thesis",
                created_at="2026-12-30T14:01:00+00:00",
            )
            cit1 = store.save_research_citation(
                tid,
                tool="robinhood_fundamentals",
                revision_id=rev1,
                symbol="nvda",
                captured_at="2026-12-30T14:00:30+00:00",
                key_metrics={"pe_ratio": 42.1, "market_cap_b": 3400.0},
                summary="Fundamentals snapshot prior to v1 memo.",
            )
            run1 = store.save_desk_run(
                tid,
                round_num=1,
                logical_desk="risk_desk",
                physical_provider="codex",
                failover_from="claude",
                failover_reason="rate_limit_429",
                is_same_provider_subagent=True,
                status="completed",
                latency_ms=1420,
                created_at="2026-12-30T14:02:00+00:00",
            )
            rep1 = store.save_thread_reply(
                tid,
                round_num=1,
                desk_id="risk_desk",
                verdict="revise",
                revision_id=rev1,
                confidence=0.68,
                rationale="Tighten stop and reduce size given upcoming FOMC.",
                gaps=["Missing earnings date check", "Reduce notional to <= $150"],
                created_at="2026-12-30T14:02:30+00:00",
            )
            cit2 = store.save_research_citation(
                tid,
                tool="robinhood_earnings",
                reply_id=rep1,
                symbol="NVDA",
                captured_at="2026-12-30T14:02:15+00:00",
                key_metrics={"next_earnings": "2027-02-24"},
                summary="Confirmed no earnings within 30d window.",
            )

            # Transition to IN_REVISION
            updated = store.update_thread_status(
                tid,
                "IN_REVISION",
                current_round=2,
                updated_at="2026-12-30T14:03:00+00:00",
            )
            assert updated is True

            # Round 2: v2 revision + approvals + CIO comment
            rev2 = store.save_memo_revision(
                tid,
                version_num=2,
                desk_id="equity_pm",
                memo_kind="trade_pick",
                thesis="NVDA reclaiming 20d EMA; sized conservatively ahead of FOMC.",
                evidence={"pe_fwd": 31.2, "next_earnings": "2027-02-24"},
                trade_params={
                    "side": "BUY",
                    "entry": 140.0,
                    "stop": 135.0,
                    "target": 156.0,
                    "notional_usd": 140.0,
                },
                bear_case="FOMC hawkish surprise.",
                changes_summary="Tightened stop to 135 and reduced notional to $140.",
                created_at="2026-12-30T14:04:00+00:00",
            )
            run2 = store.save_desk_run(
                tid,
                round_num=2,
                logical_desk="macro_desk",
                physical_provider="gemini",
                is_same_provider_subagent=False,
                status="completed",
                latency_ms=890,
                created_at="2026-12-30T14:04:30+00:00",
            )
            rep2 = store.save_thread_reply(
                tid,
                round_num=2,
                desk_id="risk_desk",
                verdict="APPROVE",
                revision_id=rev2,
                confidence=0.84,
                rationale="Risk budget and stop now compliant.",
                gaps=[],
                created_at="2026-12-30T14:05:00+00:00",
            )
            rep3 = store.save_thread_reply(
                tid,
                round_num=2,
                desk_id="cio",
                verdict="CIO_COMMENT",
                revision_id=rev2,
                confidence=None,
                rationale="Proceed to PolicyEngine and dry-run review.",
                created_at="2026-12-30T14:05:30+00:00",
            )

            # Transition to CONSENSUS_APPROVED with policy audit, then EXECUTED with execution audit
            store.update_thread_status(
                tid,
                "CONSENSUS_APPROVED",
                policy_audit={"allowed": True, "violations": []},
                updated_at="2026-12-30T14:06:00+00:00",
            )
            store.update_thread_status(
                tid,
                "EXECUTED",
                execution_audit={"dry_run": True, "status": "reviewed_dry_run"},
                updated_at="2026-12-30T14:07:00+00:00",
            )

            detail = store.get_thread_detail(tid)
            assert detail is not None
            assert detail["thread_id"] == tid
            assert detail["session_id"] == sid
            assert detail["symbol"] == "NVDA"
            assert detail["memo_kind"] == "trade_pick"
            assert detail["originating_desk"] == "equity_pm"
            assert detail["status"] == "EXECUTED"
            assert detail["current_round"] == 2
            assert detail["latest_revision_id"] == rev2
            # Updating execution_audit did not wipe policy_audit
            assert detail["policy_audit"] == {"allowed": True, "violations": []}
            assert detail["execution_audit"] == {"dry_run": True, "status": "reviewed_dry_run"}

            assert [r["revision_id"] for r in detail["revisions"]] == [rev1, rev2]
            assert [r["version_num"] for r in detail["revisions"]] == [1, 2]
            assert detail["revisions"][1]["trade_params"]["notional_usd"] == 140.0

            assert [r["reply_id"] for r in detail["replies"]] == [rep1, rep2, rep3]
            assert [r["verdict"] for r in detail["replies"]] == ["REVISE", "APPROVE", "CIO_COMMENT"]
            assert detail["replies"][0]["gaps"] == [
                "Missing earnings date check",
                "Reduce notional to <= $150",
            ]

            assert [c["citation_id"] for c in detail["citations"]] == [cit1, cit2]
            assert detail["citations"][0]["revision_id"] == rev1
            assert detail["citations"][0]["reply_id"] is None
            assert detail["citations"][1]["reply_id"] == rep1
            assert detail["citations"][1]["key_metrics"] == {"next_earnings": "2027-02-24"}

            assert [d["run_id"] for d in detail["desk_runs"]] == [run1, run2]
            assert detail["desk_runs"][0]["failover_from"] == "claude"
            assert detail["desk_runs"][0]["failover_reason"] == "rate_limit_429"
            assert detail["desk_runs"][0]["is_same_provider_subagent"] is True
            assert detail["desk_runs"][0]["latency_ms"] == 1420
            assert detail["desk_runs"][1]["is_same_provider_subagent"] is False

    def test_strategy_thread_with_nullable_symbol_and_cio_veto(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()

            tid = store.create_thread(
                title="Mean-reversion pairs strategy S23",
                originating_desk="quant_desk",
                memo_kind="strategy",
                symbol=None,
                created_at="2026-12-30T15:00:00+00:00",
            )
            rev1 = store.save_memo_revision(
                tid,
                version_num=1,
                desk_id="quant_desk",
                memo_kind="strategy",
                thesis="Cointegrated ETF pairs z-score entry at 2.0.",
                trade_params={"entry_z": 2.0, "exit_z": 0.2, "max_holding_days": 10},
                created_at="2026-12-30T15:01:00+00:00",
            )
            store.save_thread_reply(
                tid,
                round_num=1,
                desk_id="cio",
                verdict="CIO_VETO",
                revision_id=rev1,
                rationale="Requires PDT impact analysis before activation.",
                created_at="2026-12-30T15:02:00+00:00",
            )
            store.update_thread_status(tid, "KILLED", updated_at="2026-12-30T15:03:00+00:00")

            detail = store.get_thread_detail(tid)
            assert detail is not None
            assert detail["symbol"] is None
            assert detail["session_id"] is None
            assert detail["status"] == "KILLED"
            assert detail["replies"][0]["verdict"] == "CIO_VETO"
            assert store.get_thread_detail("does-not-exist") is None

    def test_list_threads_filtering_and_ordering(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            t1 = store.create_thread(
                "T1", "equity_pm", symbol="AAPL", status="OPEN", updated_at="2026-12-30T10:00:00+00:00"
            )
            t2 = store.create_thread(
                "T2", "equity_pm", symbol="NVDA", status="KILLED", updated_at="2026-12-30T11:00:00+00:00"
            )
            t3 = store.create_thread(
                "T3", "quant_desk", symbol="NVDA", status="OPEN", updated_at="2026-12-30T12:00:00+00:00"
            )

            assert [t["thread_id"] for t in store.list_threads()] == [t3, t2, t1]
            assert [t["thread_id"] for t in store.list_threads(limit=2)] == [t3, t2]
            assert [t["thread_id"] for t in store.list_threads(status="open")] == [t3, t1]
            assert [t["thread_id"] for t in store.list_threads(symbol="nvda")] == [t3, t2]
            assert [t["thread_id"] for t in store.list_threads(status="KILLED", symbol="NVDA")] == [t2]

            with pytest.raises(ValueError, match="limit"):
                store.list_threads(limit=-1)

    def test_ic_memory_save_and_query(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            tid = store.create_thread("NVDA momentum", "equity_pm", symbol="NVDA")

            m1 = store.save_ic_memory(
                outcome="win",
                summary="NVDA breakout hit target cleanly.",
                thread_id=tid,
                symbol="nvda",
                strategy_name="S1_momentum",
                pnl_usd=42.5,
                lessons=["Tight stops under 20d EMA preserved R:R"],
                tags=["momentum", "semis"],
                created_at="2026-12-28T16:00:00+00:00",
            )
            m2 = store.save_ic_memory(
                outcome="LOSS",
                summary="Stopped out on CPI print.",
                symbol="NVDA",
                strategy_name="S1_momentum",
                pnl_usd=-18.0,
                lessons=["Avoid full size before CPI"],
                tags=["macro", "semis"],
                created_at="2026-12-29T16:00:00+00:00",
            )
            m3 = store.save_ic_memory(
                outcome="LESSON",
                summary="Check 30d wash-sale window before re-entry.",
                symbol=None,
                strategy_name="S2_mean_reversion",
                pnl_usd=None,
                lessons=["Always run PolicyEngine wash-sale check"],
                tags=["policy", "risk"],
                created_at="2026-12-30T16:00:00+00:00",
            )

            all_mem = store.query_ic_memory()
            assert [m["memory_id"] for m in all_mem] == [m3, m2, m1]

            nvda_mem = store.query_ic_memory(symbol="nvda")
            assert [m["memory_id"] for m in nvda_mem] == [m2, m1]
            assert nvda_mem[1]["pnl_usd"] == 42.5
            assert nvda_mem[1]["lessons"] == ["Tight stops under 20d EMA preserved R:R"]

            assert [m["memory_id"] for m in store.query_ic_memory(outcome="WIN")] == [m1]
            assert [m["memory_id"] for m in store.query_ic_memory(strategy_name="S2_mean_reversion")] == [m3]
            assert [m["memory_id"] for m in store.query_ic_memory(thread_id=tid)] == [m1]
            assert [m["memory_id"] for m in store.query_ic_memory(tag="SEMIS")] == [m2, m1]
            assert [m["memory_id"] for m in store.query_ic_memory(tag="semis", limit=1)] == [m2]


class TestV3PostgresDDLAndParams:
    def test_postgres_ddl_includes_v3_tables_and_indexes(self) -> None:
        fake_conn = _FakePgConnection()
        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            schema="trading_council",
            connection_factory=lambda: fake_conn,
        )
        store.init_schema()
        sql_stmts = [sql for sql, _ in fake_conn.executed]
        joined = "\n".join(sql_stmts)

        v3_tables = [
            "trading_council.research_threads",
            "trading_council.memo_revisions",
            "trading_council.thread_replies",
            "trading_council.research_citations",
            "trading_council.desk_runs",
            "trading_council.ic_memory",
        ]
        for tbl in v3_tables:
            assert f"CREATE TABLE IF NOT EXISTS {tbl}" in joined

        expected_indexes = [
            "CREATE INDEX IF NOT EXISTS idx_research_threads_status ON trading_council.research_threads (status)",
            "CREATE INDEX IF NOT EXISTS idx_research_threads_symbol ON trading_council.research_threads (symbol)",
            "CREATE INDEX IF NOT EXISTS idx_memo_revisions_thread ON trading_council.memo_revisions (thread_id)",
            "CREATE INDEX IF NOT EXISTS idx_thread_replies_thread ON trading_council.thread_replies (thread_id)",
            "CREATE INDEX IF NOT EXISTS idx_research_citations_thread ON trading_council.research_citations (thread_id)",
            "CREATE INDEX IF NOT EXISTS idx_desk_runs_thread ON trading_council.desk_runs (thread_id)",
            "CREATE INDEX IF NOT EXISTS idx_ic_memory_thread ON trading_council.ic_memory (thread_id)",
            "CREATE INDEX IF NOT EXISTS idx_ic_memory_symbol ON trading_council.ic_memory (symbol)",
        ]
        for idx in expected_indexes:
            assert idx in sql_stmts

    def test_postgres_v3_write_methods_use_percent_s_and_native_bool(self) -> None:
        fake_conn = _FakePgConnection()
        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            connection_factory=lambda: fake_conn,
        )
        tid = store.create_thread("PG thread", "equity_pm", symbol="MSFT")
        rid = store.save_memo_revision(tid, 1, "equity_pm", "Thesis", update_thread=True)
        store.save_research_citation(tid, "robinhood_quote", revision_id=rid, symbol="MSFT")
        store.save_desk_run(
            tid,
            1,
            "risk_desk",
            "codex",
            failover_from="claude",
            failover_reason="timeout",
            is_same_provider_subagent=True,
        )
        store.save_thread_reply(tid, 1, "risk_desk", "APPROVE", revision_id=rid, confidence=0.9)
        store.update_thread_status(tid, "CONSENSUS_APPROVED", policy_audit={"allowed": True})
        store.save_ic_memory("LESSON", "Good lesson", thread_id=tid, symbol="MSFT", tags=["pg"])

        # create_thread (1) + save_memo_revision insert+update (2) + citation (1) + desk_run (1)
        # + reply (1) + update_thread_status (1) + save_ic_memory (1) = 8 statements
        assert len(fake_conn.executed) == 8
        for sql, params in fake_conn.executed:
            assert "?" not in sql
            assert "%s" in sql
            assert isinstance(params, tuple)
            assert sql.count("%s") == len(params)
            assert "trading_council." in sql

        # desk_run is_same_provider_subagent must be native Python bool on Postgres
        desk_run_params = fake_conn.executed[4][1]
        assert desk_run_params[7] is True
