"""Unit tests for src/council_store.py (SQLite + mocked Postgres psycopg v3)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from src.council_store import CouncilStore, VALID_VOTE_VERDICTS


# ---------------------------------------------------------------------------
# Fake psycopg v3 connection/cursor for offline Postgres DDL & SQL tests
# ---------------------------------------------------------------------------


class _FakePgCursor:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log
        self.description: list[tuple[str]] | None = None
        self._rows: list[tuple[Any, ...]] = []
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
        self.next_cursor: _FakePgCursor | None = None

    def cursor(self) -> _FakePgCursor:
        if self.next_cursor is not None:
            cur = self.next_cursor
            self.next_cursor = None
            return cur
        return _FakePgCursor(self.executed)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Domain isolation & configuration tests
# ---------------------------------------------------------------------------


def test_zero_neuros_imports_in_council_store() -> None:
    path = Path(__file__).resolve().parent.parent / "src" / "council_store.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("neuros")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("neuros")


def test_invalid_schema_name_rejected() -> None:
    with pytest.raises(ValueError, match="Invalid SQL schema"):
        CouncilStore(":memory:", schema="trading_council; DROP TABLE users")


def test_unsupported_dsn_scheme_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported database DSN"):
        CouncilStore("mysql://user:pass@localhost/db")


def test_from_env_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COUNCIL_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # 1. Fallback to default when neither env var is set
    default_store = CouncilStore.from_env(default="sqlite:///:memory:", schema="custom_schema")
    assert default_store.dsn == "sqlite:///:memory:"
    assert default_store.backend == "sqlite"
    assert default_store.schema == "custom_schema"

    # 2. DATABASE_URL used when COUNCIL_DATABASE_URL is unset
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db.internal:5432/app")
    db_url_store = CouncilStore.from_env()
    assert db_url_store.dsn == "postgresql://user:pass@db.internal:5432/app"
    assert db_url_store.backend == "postgres"

    # 3. COUNCIL_DATABASE_URL takes precedence over DATABASE_URL
    monkeypatch.setenv("COUNCIL_DATABASE_URL", "postgresql://council:pw@council-db:5432/council")
    council_store = CouncilStore.from_env()
    assert council_store.dsn == "postgresql://council:pw@council-db:5432/council"
    assert council_store.backend == "postgres"

    # 4. Custom env_var takes precedence over DATABASE_URL
    monkeypatch.setenv("CUSTOM_COUNCIL_DSN", "sqlite:///custom.db")
    custom_store = CouncilStore.from_env(env_var="CUSTOM_COUNCIL_DSN")
    assert custom_store.dsn == "sqlite:///custom.db"
    assert custom_store.backend == "sqlite"


# ---------------------------------------------------------------------------
# SQLite :memory: and file-backed lifecycle tests
# ---------------------------------------------------------------------------


class TestCouncilStoreSQLite:
    def test_init_schema_is_idempotent(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            # Calling init_schema repeatedly must not fail or drop data
            sid = store.create_session("2026-12-30", "scheduled")
            store.init_schema()
            sessions = store.list_sessions()
            assert len(sessions) == 1
            assert sessions[0]["id"] == sid

    def test_full_session_lifecycle_and_nested_detail(self) -> None:
        with CouncilStore("sqlite:///:memory:") as store:
            store.init_schema()

            sid = store.create_session(
                "2026-12-30",
                "scheduled",
                snapshot={"equity_usd": 1025.50, "open_positions": 2},
                started_at="2026-12-30T14:00:00+00:00",
            )
            assert isinstance(sid, str) and len(sid) > 0

            # Proposal 1 (approved & dry-run executed)
            p1 = store.save_proposal(
                sid,
                agent_name="claude",
                ticker="NVDA",
                side="BUY",
                sleeve="active",
                instrument="stock",
                thesis="Momentum breakout above 20d EMA with tight stop",
                entry_price=140.0,
                stop_price=133.0,
                target_price=154.0,
                notional_usd=180.0,
                risk_usd=18.0,
                horizon="5d",
                raw={"confidence": 0.78, "catalysts": ["AI capex"]},
                created_at="2026-12-30T14:01:00+00:00",
            )

            # Proposal 2 (rejected by policy)
            p2 = store.save_proposal(
                sid,
                agent_name="gemini",
                ticker="GOOGL",
                side="BUY",
                sleeve="long_term",
                instrument="stock",
                thesis="Banned ticker test",
                notional_usd=150.0,
                risk_usd=15.0,
                created_at="2026-12-30T14:02:00+00:00",
            )

            # Critiques on p1
            c1 = store.save_critique(
                sid, p1, "codex", "Solid R:R, watch semiconductor ETF correlation.",
                created_at="2026-12-30T14:03:00+00:00",
            )
            c2 = store.save_critique(
                sid, p1, "gemini", "Agree on setup; ensure stop stays below 133.",
                created_at="2026-12-30T14:04:00+00:00",
            )

            # Votes on p1 (case-insensitive normalization)
            v1 = store.save_vote(
                sid, p1, "claude", "approve", confidence=0.80, rationale="Primary thesis",
                created_at="2026-12-30T14:05:00+00:00",
            )
            v2 = store.save_vote(
                sid, p1, "codex", "APPROVE", confidence=0.75, rationale="Good risk budget",
                created_at="2026-12-30T14:06:00+00:00",
            )
            v3 = store.save_vote(
                sid, p1, "gemini", "REVISE", confidence=0.60, rationale="Trim size slightly",
                created_at="2026-12-30T14:07:00+00:00",
            )

            # Policy verdicts
            pv1 = store.save_policy_verdict(
                sid,
                p1,
                allowed=True,
                kill_switch_level="none",
                size_multiplier=1.0,
                violations=[],
                consensus_approvals=2,
                consensus_total=3,
                created_at="2026-12-30T14:08:00+00:00",
            )
            pv2 = store.save_policy_verdict(
                sid,
                p2,
                allowed=False,
                kill_switch_level="none",
                size_multiplier=1.0,
                violations=[{"rule": "banned_ticker", "detail": "GOOGL is banned"}],
                consensus_approvals=0,
                consensus_total=3,
                created_at="2026-12-30T14:08:30+00:00",
            )

            # Execution record for p1
            e1 = store.save_execution_record(
                sid,
                p1,
                ticker="NVDA",
                side="BUY",
                dry_run=True,
                status="reviewed_dry_run",
                review_payload={"estimated_cost": 180.0, "warnings": []},
                place_payload=None,
                error_message=None,
                created_at="2026-12-30T14:09:00+00:00",
            )

            store.complete_session(
                sid,
                status="completed",
                summary="1 proposal approved (dry-run), 1 rejected by policy.",
                completed_at="2026-12-30T14:10:00+00:00",
            )

            detail = store.get_session_detail(sid)
            assert detail is not None
            assert detail["id"] == sid
            assert detail["run_date"] == "2026-12-30"
            assert detail["status"] == "completed"
            assert detail["trigger_source"] == "scheduled"
            assert detail["snapshot"] == {"equity_usd": 1025.50, "open_positions": 2}
            assert detail["summary"] == "1 proposal approved (dry-run), 1 rejected by policy."
            assert detail["started_at"] == "2026-12-30T14:00:00+00:00"
            assert detail["completed_at"] == "2026-12-30T14:10:00+00:00"

            assert len(detail["proposals"]) == 2
            prop1, prop2 = detail["proposals"]

            assert prop1["id"] == p1
            assert prop1["ticker"] == "NVDA"
            assert prop1["raw"] == {"confidence": 0.78, "catalysts": ["AI capex"]}
            assert [c["id"] for c in prop1["critiques"]] == [c1, c2]
            assert [v["id"] for v in prop1["votes"]] == [v1, v2, v3]
            assert [v["verdict"] for v in prop1["votes"]] == ["APPROVE", "APPROVE", "REVISE"]
            assert prop1["policy_verdict"]["id"] == pv1
            assert prop1["policy_verdict"]["allowed"] is True
            assert prop1["policy_verdict"]["violations"] == []
            assert prop1["policy_verdict"]["consensus_approvals"] == 2
            assert prop1["policy_verdict"]["consensus_total"] == 3
            assert len(prop1["execution_records"]) == 1
            assert prop1["execution_records"][0]["id"] == e1
            assert prop1["execution_records"][0]["dry_run"] is True
            assert prop1["execution_records"][0]["review_payload"] == {
                "estimated_cost": 180.0,
                "warnings": [],
            }
            assert prop1["execution_records"][0]["place_payload"] is None

            assert prop2["id"] == p2
            assert prop2["critiques"] == []
            assert prop2["votes"] == []
            assert prop2["policy_verdict"]["id"] == pv2
            assert prop2["policy_verdict"]["allowed"] is False
            assert prop2["policy_verdict"]["violations"] == [
                {"rule": "banned_ticker", "detail": "GOOGL is banned"}
            ]
            assert prop2["execution_records"] == []

    def test_get_session_detail_returns_none_when_missing(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            assert store.get_session_detail("nonexistent-id") is None

    def test_list_sessions_ordering_and_limit(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            s1 = store.create_session("2026-12-28", "scheduled", started_at="2026-12-28T13:30:00+00:00")
            s2 = store.create_session("2026-12-29", "scheduled", started_at="2026-12-29T13:30:00+00:00")
            s3 = store.create_session("2026-12-30", "manual", started_at="2026-12-30T13:30:00+00:00")

            all_sessions = store.list_sessions(limit=20)
            assert [s["id"] for s in all_sessions] == [s3, s2, s1]

            top_two = store.list_sessions(limit=2)
            assert [s["id"] for s in top_two] == [s3, s2]

            with pytest.raises(ValueError, match="limit"):
                store.list_sessions(limit=-1)

    def test_vote_verdict_validation(self) -> None:
        assert VALID_VOTE_VERDICTS == frozenset({"APPROVE", "REVISE", "REJECT"})
        with CouncilStore(":memory:") as store:
            store.init_schema()
            sid = store.create_session("2026-12-30")
            pid = store.save_proposal(sid, "claude", "AAPL", "BUY")
            with pytest.raises(ValueError, match="Invalid vote verdict"):
                store.save_vote(sid, pid, "codex", "ABSTAIN")

    def test_sqlite_file_persistence(self, tmp_path: Path) -> None:
        db_file = tmp_path / "council.db"
        dsn = f"sqlite:///{db_file}"

        with CouncilStore(dsn) as store:
            store.init_schema()
            sid = store.create_session("2026-12-30", "manual", summary="persisted")

        with CouncilStore(dsn) as store2:
            detail = store2.get_session_detail(sid)
            assert detail is not None
            assert detail["summary"] == "persisted"


# ---------------------------------------------------------------------------
# PostgreSQL DDL & parameter-style verification (mocked psycopg)
# ---------------------------------------------------------------------------


class TestCouncilStorePostgresMocked:
    def test_postgres_ddl_creates_schema_and_qualified_tables(self) -> None:
        fake_conn = _FakePgConnection()
        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            schema="trading_council",
            connection_factory=lambda: fake_conn,
        )
        assert store.backend == "postgres"

        store.init_schema()
        assert fake_conn.commits == 1

        sql_stmts = [sql for sql, _ in fake_conn.executed]
        assert sql_stmts[0] == "CREATE SCHEMA IF NOT EXISTS trading_council"

        expected_tables = [
            "trading_council.council_sessions",
            "trading_council.council_proposals",
            "trading_council.council_critiques",
            "trading_council.council_votes",
            "trading_council.policy_verdicts",
            "trading_council.execution_records",
        ]
        joined = "\n".join(sql_stmts)
        for tbl in expected_tables:
            assert f"CREATE TABLE IF NOT EXISTS {tbl}" in joined

        assert "JSONB" in joined
        assert "TIMESTAMPTZ" in joined
        assert "BOOLEAN" in joined

        expected_session_indexes = [
            "CREATE INDEX IF NOT EXISTS idx_council_proposals_session ON trading_council.council_proposals (session_id)",
            "CREATE INDEX IF NOT EXISTS idx_council_critiques_session ON trading_council.council_critiques (session_id)",
            "CREATE INDEX IF NOT EXISTS idx_council_votes_session ON trading_council.council_votes (session_id)",
            "CREATE INDEX IF NOT EXISTS idx_policy_verdicts_session ON trading_council.policy_verdicts (session_id)",
            "CREATE INDEX IF NOT EXISTS idx_execution_records_session ON trading_council.execution_records (session_id)",
        ]
        for idx_stmt in expected_session_indexes:
            assert idx_stmt in sql_stmts

    def test_postgres_uses_percent_s_placeholders_and_bool_params(self) -> None:
        fake_conn = _FakePgConnection()
        store = CouncilStore(
            "postgresql+psycopg://neuros:secret@localhost:5432/neuros",
            connection_factory=lambda: fake_conn,
        )
        assert store.backend == "postgres"
        assert store._pg_dsn == "postgresql://neuros:secret@localhost:5432/neuros"

        sid = store.create_session("2026-12-30", "scheduled", snapshot={"equity": 1000})
        pid = store.save_proposal(sid, "claude", "MSFT", "BUY", notional_usd=150.0)
        store.save_critique(sid, pid, "codex", "Looks good")
        store.save_vote(sid, pid, "gemini", "APPROVE", confidence=0.85)
        store.save_policy_verdict(sid, pid, allowed=True, violations=[])
        store.save_execution_record(sid, pid, "MSFT", "BUY", dry_run=True, status="dry_run")
        store.complete_session(sid, "completed", summary="done")

        assert len(fake_conn.executed) == 7
        for sql, params in fake_conn.executed:
            assert "?" not in sql
            assert "%s" in sql
            assert isinstance(params, tuple)
            assert sql.count("%s") == len(params)
            assert "trading_council." in sql

        # Policy verdict allowed & execution dry_run must be native Python bools for Postgres
        verdict_params = fake_conn.executed[4][1]
        assert verdict_params[3] is True
        exec_params = fake_conn.executed[5][1]
        assert exec_params[5] is True

    def test_postgres_rollback_on_cursor_error(self) -> None:
        class _FailingCursor(_FakePgCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                raise RuntimeError("simulated db error")

        fake_conn = _FakePgConnection()
        fake_conn.next_cursor = _FailingCursor(fake_conn.executed)
        store = CouncilStore(
            "postgres://localhost/neuros",
            connection_factory=lambda: fake_conn,
        )
        with pytest.raises(RuntimeError, match="simulated db error"):
            store.create_session("2026-12-30")
        assert fake_conn.rollbacks == 1
        assert fake_conn.commits == 0

    def test_postgres_list_sessions_hydrates_native_jsonb_and_datetime(self) -> None:
        from datetime import datetime, timezone

        fake_conn = _FakePgConnection()
        cur = _FakePgCursor(fake_conn.executed)
        cur.description = [
            ("id",),
            ("run_date",),
            ("status",),
            ("trigger_source",),
            ("snapshot_json",),
            ("summary",),
            ("started_at",),
            ("completed_at",),
        ]
        ts = datetime(2026, 12, 30, 14, 0, 0, tzinfo=timezone.utc)
        cur._rows = [
            ("sess-1", "2026-12-30", "completed", "scheduled", {"equity_usd": 1050.0}, "ok", ts, ts)
        ]
        fake_conn.next_cursor = cur

        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            connection_factory=lambda: fake_conn,
        )
        rows = store.list_sessions(limit=5)
        assert len(rows) == 1
        assert rows[0]["id"] == "sess-1"
        assert rows[0]["snapshot"] == {"equity_usd": 1050.0}
        assert rows[0]["snapshot_json"] == '{"equity_usd": 1050.0}'
        assert rows[0]["started_at"] == "2026-12-30T14:00:00+00:00"
        assert "%s" in fake_conn.executed[0][0]
        assert fake_conn.executed[0][1] == (5,)

    def test_postgres_reconnects_when_cached_connection_closed(self) -> None:
        conns = [_FakePgConnection(), _FakePgConnection()]
        created: list[_FakePgConnection] = []

        def factory() -> _FakePgConnection:
            conn = conns[len(created)]
            created.append(conn)
            return conn

        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            connection_factory=factory,
        )

        store.create_session("2026-12-30", "scheduled")
        assert len(created) == 1
        assert len(conns[0].executed) == 1

        # Simulate server-side dropped/closed connection
        conns[0].closed = True

        store.create_session("2026-12-31", "manual")
        assert len(created) == 2
        assert store._conn is conns[1]
        assert len(conns[1].executed) == 1
        assert conns[1].commits == 1

    def test_postgres_dead_connection_rollback_failure_preserves_original_error_and_resets_conn(
        self,
    ) -> None:
        class _BrokenSocketCursor(_FakePgCursor):
            def execute(self, sql: str, params: Any = None) -> None:
                raise ConnectionError("server closed the connection unexpectedly")

        class _BrokenRollbackConnection(_FakePgConnection):
            def rollback(self) -> None:
                self.rollbacks += 1
                raise OSError("broken pipe during rollback")

        dead_conn = _BrokenRollbackConnection()
        dead_conn.next_cursor = _BrokenSocketCursor(dead_conn.executed)
        fresh_conn = _FakePgConnection()
        conns = [dead_conn, fresh_conn]
        calls = 0

        def factory() -> _FakePgConnection:
            nonlocal calls
            conn = conns[calls]
            calls += 1
            return conn

        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            connection_factory=factory,
        )

        with pytest.raises(ConnectionError, match="server closed the connection unexpectedly"):
            store.create_session("2026-12-30")

        assert dead_conn.rollbacks == 1
        assert store._conn is None

        # Next operation should transparently reconnect using the factory
        store.create_session("2026-12-30", "retry")
        assert calls == 2
        assert store._conn is fresh_conn
        assert fresh_conn.commits == 1

    def test_postgres_closed_connection_after_error_resets_cached_conn(self) -> None:
        class _ClosingOnErrorCursor(_FakePgCursor):
            def __init__(self, conn: _FakePgConnection) -> None:
                super().__init__(conn.executed)
                self._conn = conn

            def execute(self, sql: str, params: Any = None) -> None:
                self._conn.closed = True
                raise RuntimeError("connection dropped mid-query")

        first_conn = _FakePgConnection()
        first_conn.next_cursor = _ClosingOnErrorCursor(first_conn)
        second_conn = _FakePgConnection()
        conns = [first_conn, second_conn]
        calls = 0

        def factory() -> _FakePgConnection:
            nonlocal calls
            conn = conns[calls]
            calls += 1
            return conn

        store = CouncilStore(
            "postgresql://neuros:secret@localhost:5432/neuros",
            connection_factory=factory,
        )

        with pytest.raises(RuntimeError, match="connection dropped mid-query"):
            store.create_session("2026-12-30")

        assert first_conn.rollbacks == 1
        assert store._conn is None

        store.create_session("2026-12-30", "after-reconnect")
        assert calls == 2
        assert store._conn is second_conn
        assert second_conn.commits == 1
