"""Unified Postgres (psycopg v3) and SQLite persistence store for Trading Council v2/v3.

Stores v2 3-agent deliberation sessions, proposals, peer critiques, votes,
deterministic PolicyEngine verdicts, and Robinhood execution records, plus
v3 persistent multi-round Investment Committee (IC) research threads, memo
revisions, citations, desk runs (with failover metadata), thread replies,
and IC institutional memory.

Domain isolation: this module uses only Python stdlib plus an optional lazy
import of ``psycopg`` (v3) when a PostgreSQL DSN is configured. It has zero
imports from ``neuros``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping, Sequence

VALID_VOTE_VERDICTS = frozenset({"APPROVE", "REVISE", "REJECT"})
THREAD_STATUSES = frozenset({"OPEN", "IN_REVISION", "CONSENSUS_APPROVED", "EXECUTED", "KILLED"})
REPLY_VERDICTS = frozenset({"APPROVE", "REVISE", "REJECT", "CIO_COMMENT", "CIO_VETO"})
MEMO_KINDS = frozenset({"trade_pick", "strategy"})
IC_MEMORY_OUTCOMES = frozenset({"WIN", "LOSS", "KILLED", "LESSON"})
SUBSCRIPTION_ROLES = frozenset({"author", "peer", "specialist"})
THREAD_EVENT_TYPES = frozenset(
    {"memo_posted", "peer_replied", "revision_requested", "cio_challenge", "consensus_approved"}
)
THREAD_EVENT_STATUSES = frozenset({"pending", "processing", "done", "failed"})
_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_POSTGRES_PREFIXES = ("postgresql://", "postgres://", "postgresql+psycopg://")
_UNSET: Any = object()


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _to_json_str(value: Any) -> str | None:
    """Serialize a Python object to a JSON string (passthrough for str/None)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, default=str)


def _from_json(value: Any) -> Any:
    """Deserialize a JSON string (or return already-decoded values as-is)."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _normalize_ts(value: Any) -> str | None:
    """Normalize datetime or string timestamps to ISO-8601 strings."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_dict(cursor: Any, row: Any) -> dict[str, Any]:
    """Convert a DB-API row (tuple, sqlite3.Row, or mapping) to a plain dict."""
    if isinstance(row, dict):
        return dict(row)
    if isinstance(row, sqlite3.Row):
        return dict(row)
    description = getattr(cursor, "description", None)
    if description is None:
        raise TypeError("Cursor has no description to map tuple rows to dicts")
    columns = [col[0] for col in description]
    return dict(zip(columns, row))


def _parse_sqlite_path(dsn: str) -> str:
    """Extract the SQLite database path from a DSN or raw path."""
    if dsn == ":memory:" or dsn == "sqlite:///:memory:":
        return ":memory:"
    if dsn.startswith("sqlite:///"):
        return dsn[len("sqlite:///") :]
    if dsn.startswith("sqlite://"):
        path = dsn[len("sqlite://") :]
        return path or ":memory:"
    return dsn


class CouncilStore:
    """Unified persistence store supporting PostgreSQL (psycopg v3) and SQLite.

    Parameters
    ----------
    dsn:
        Database connection string. Supports:
        - ``"postgresql://..."`` / ``"postgres://..."`` / ``"postgresql+psycopg://..."``
        - ``"sqlite:///path/to/file.db"`` / ``"sqlite:///:memory:"`` / ``":memory:"``
    schema:
        PostgreSQL schema name (default ``"trading_council"``). Ignored on SQLite.
    connection_factory:
        Optional callable returning a DB-API connection (primarily for testing
        PostgreSQL behavior with a mocked ``psycopg`` connection).
    """

    def __init__(
        self,
        dsn: str = ":memory:",
        *,
        schema: str = "trading_council",
        backend: str | None = None,
        connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not _SCHEMA_NAME_RE.match(schema):
            raise ValueError(f"Invalid SQL schema identifier: {schema!r}")

        self.dsn = dsn
        self.schema = schema
        self._connection_factory = connection_factory
        self._lock = threading.RLock()
        self._conn: Any = None

        if dsn.startswith(_POSTGRES_PREFIXES):
            inferred_backend = "postgres"
            if dsn.startswith("postgresql+psycopg://"):
                self._pg_dsn = "postgresql://" + dsn[len("postgresql+psycopg://") :]
            else:
                self._pg_dsn = dsn
            self._sqlite_path: str | None = None
        elif (
            dsn == ":memory:"
            or dsn.startswith("sqlite://")
            or dsn.endswith((".db", ".sqlite", ".sqlite3"))
            or "://" not in dsn
        ):
            inferred_backend = "sqlite"
            self._pg_dsn = ""
            self._sqlite_path = _parse_sqlite_path(dsn)
        else:
            raise ValueError(f"Unsupported database DSN scheme: {dsn!r}")

        if backend is not None:
            normalized_backend = backend.strip().lower()
            if normalized_backend not in ("postgres", "sqlite"):
                raise ValueError(
                    f"Unsupported backend {backend!r}; must be 'postgres' or 'sqlite'"
                )
            if normalized_backend != inferred_backend:
                raise ValueError(
                    f"Backend {normalized_backend!r} conflicts with DSN {dsn!r}"
                )
            self.backend = normalized_backend
        else:
            self.backend = inferred_backend

    @classmethod
    def from_env(
        cls,
        env_var: str = "COUNCIL_DATABASE_URL",
        default: str = ":memory:",
        *,
        schema: str = "trading_council",
    ) -> CouncilStore:
        """Construct a store from environment variables with SQLite fallback."""
        dsn = os.environ.get(env_var) or os.environ.get("DATABASE_URL") or default
        return cls(dsn=dsn, schema=schema)

    # ------------------------------------------------------------------
    # Connection & SQL helpers
    # ------------------------------------------------------------------

    def _table(self, name: str) -> str:
        if self.backend == "postgres":
            return f"{self.schema}.{name}"
        return name

    def _prepare_sql(self, sql: str) -> str:
        if self.backend == "postgres":
            return sql.replace("?", "%s")
        return sql

    def _get_connection(self) -> Any:
        if self._conn is not None:
            if not getattr(self._conn, "closed", False):
                return self._conn
            self._conn = None

        if self._connection_factory is not None:
            self._conn = self._connection_factory()
            return self._conn

        if self.backend == "postgres":
            import psycopg  # Lazy import to keep SQLite usage dependency-free

            self._conn = psycopg.connect(self._pg_dsn)
            return self._conn

        assert self._sqlite_path is not None
        conn = sqlite3.connect(self._sqlite_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if self._sqlite_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        self._conn = conn
        return self._conn

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        with self._lock:
            conn = self._get_connection()
            cursor = conn.cursor()
            try:
                yield cursor
                conn.commit()
            except Exception:
                rollback_failed = False
                try:
                    conn.rollback()
                except Exception:
                    rollback_failed = True
                if rollback_failed or getattr(conn, "closed", False):
                    if self._conn is conn:
                        self._conn = None
                raise
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass

    def close(self) -> None:
        """Close the underlying database connection if open."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> CouncilStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Schema DDL
    # ------------------------------------------------------------------

    def ddl_statements(self) -> list[str]:
        """Return idempotent DDL statements for the configured backend."""
        t_sessions = self._table("council_sessions")
        t_proposals = self._table("council_proposals")
        t_critiques = self._table("council_critiques")
        t_votes = self._table("council_votes")
        t_verdicts = self._table("policy_verdicts")
        t_executions = self._table("execution_records")

        # v3 multi-round IC thread store tables
        t_threads = self._table("research_threads")
        t_revisions = self._table("memo_revisions")
        t_replies = self._table("thread_replies")
        t_citations = self._table("research_citations")
        t_desk_runs = self._table("desk_runs")
        t_ic_memory = self._table("ic_memory")

        # v3.1 thread event queue & subscription tables
        t_subscriptions = self._table("thread_subscriptions")
        t_events = self._table("thread_events")

        if self.backend == "postgres":
            json_type = "JSONB"
            bool_type = "BOOLEAN"
            bool_false = "FALSE"
            float_type = "DOUBLE PRECISION"
            ts_type = "TIMESTAMPTZ"
        else:
            json_type = "TEXT"
            bool_type = "INTEGER"
            bool_false = "0"
            float_type = "REAL"
            ts_type = "TEXT"

        stmts: list[str] = []
        if self.backend == "postgres":
            stmts.append(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")

        stmts.extend(
            [
                f"""
                CREATE TABLE IF NOT EXISTS {t_sessions} (
                    id TEXT PRIMARY KEY,
                    run_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    trigger_source TEXT NOT NULL,
                    snapshot_json {json_type},
                    summary TEXT,
                    started_at {ts_type} NOT NULL,
                    completed_at {ts_type}
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_proposals} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES {t_sessions}(id) ON DELETE CASCADE,
                    agent_name TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    sleeve TEXT,
                    instrument TEXT,
                    thesis TEXT,
                    entry_price {float_type},
                    stop_price {float_type},
                    target_price {float_type},
                    notional_usd {float_type},
                    risk_usd {float_type},
                    horizon TEXT,
                    raw_json {json_type},
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_critiques} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES {t_sessions}(id) ON DELETE CASCADE,
                    proposal_id TEXT NOT NULL REFERENCES {t_proposals}(id) ON DELETE CASCADE,
                    reviewer_agent TEXT NOT NULL,
                    critique_text TEXT NOT NULL,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_votes} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES {t_sessions}(id) ON DELETE CASCADE,
                    proposal_id TEXT NOT NULL REFERENCES {t_proposals}(id) ON DELETE CASCADE,
                    voter_agent TEXT NOT NULL,
                    verdict TEXT NOT NULL CHECK (verdict IN ('APPROVE', 'REVISE', 'REJECT')),
                    confidence {float_type},
                    rationale TEXT,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_verdicts} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES {t_sessions}(id) ON DELETE CASCADE,
                    proposal_id TEXT NOT NULL REFERENCES {t_proposals}(id) ON DELETE CASCADE,
                    allowed {bool_type} NOT NULL,
                    kill_switch_level TEXT,
                    size_multiplier {float_type},
                    violations_json {json_type},
                    consensus_approvals INTEGER,
                    consensus_total INTEGER,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_executions} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES {t_sessions}(id) ON DELETE CASCADE,
                    proposal_id TEXT NOT NULL REFERENCES {t_proposals}(id) ON DELETE CASCADE,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    dry_run {bool_type} NOT NULL,
                    status TEXT NOT NULL,
                    review_payload_json {json_type},
                    place_payload_json {json_type},
                    error_message TEXT,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                # v3 tables
                f"""
                CREATE TABLE IF NOT EXISTS {t_threads} (
                    thread_id TEXT PRIMARY KEY,
                    session_id TEXT REFERENCES {t_sessions}(id) ON DELETE SET NULL,
                    title TEXT NOT NULL,
                    symbol TEXT,
                    memo_kind TEXT NOT NULL CHECK (memo_kind IN ('trade_pick', 'strategy')),
                    originating_desk TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('OPEN', 'IN_REVISION', 'CONSENSUS_APPROVED', 'EXECUTED', 'KILLED')),
                    current_round INTEGER NOT NULL DEFAULT 1,
                    latest_revision_id TEXT,
                    policy_audit_json {json_type},
                    execution_audit_json {json_type},
                    created_at {ts_type} NOT NULL,
                    updated_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_revisions} (
                    revision_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    version_num INTEGER NOT NULL,
                    desk_id TEXT NOT NULL,
                    memo_kind TEXT NOT NULL CHECK (memo_kind IN ('trade_pick', 'strategy')),
                    thesis TEXT NOT NULL,
                    evidence_json {json_type},
                    trade_params_json {json_type},
                    bear_case TEXT,
                    changes_summary TEXT,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_replies} (
                    reply_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    revision_id TEXT REFERENCES {t_revisions}(revision_id) ON DELETE SET NULL,
                    round_num INTEGER NOT NULL,
                    desk_id TEXT NOT NULL,
                    verdict TEXT NOT NULL CHECK (verdict IN ('APPROVE', 'REVISE', 'REJECT', 'CIO_COMMENT', 'CIO_VETO')),
                    confidence {float_type},
                    rationale TEXT,
                    gaps_json {json_type},
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_citations} (
                    citation_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    revision_id TEXT REFERENCES {t_revisions}(revision_id) ON DELETE SET NULL,
                    reply_id TEXT REFERENCES {t_replies}(reply_id) ON DELETE SET NULL,
                    tool TEXT NOT NULL,
                    symbol TEXT,
                    captured_at {ts_type} NOT NULL,
                    key_metrics_json {json_type},
                    summary TEXT
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_desk_runs} (
                    run_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    round_num INTEGER NOT NULL,
                    logical_desk TEXT NOT NULL,
                    physical_provider TEXT NOT NULL,
                    failover_from TEXT,
                    failover_reason TEXT,
                    is_same_provider_subagent {bool_type} NOT NULL DEFAULT {bool_false},
                    status TEXT NOT NULL,
                    latency_ms INTEGER,
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_ic_memory} (
                    memory_id TEXT PRIMARY KEY,
                    thread_id TEXT REFERENCES {t_threads}(thread_id) ON DELETE SET NULL,
                    symbol TEXT,
                    strategy_name TEXT,
                    outcome TEXT NOT NULL CHECK (outcome IN ('WIN', 'LOSS', 'KILLED', 'LESSON')),
                    pnl_usd {float_type},
                    summary TEXT NOT NULL,
                    lessons_json {json_type},
                    tags_json {json_type},
                    created_at {ts_type} NOT NULL
                )
                """.strip(),
                # v3.1 tables
                f"""
                CREATE TABLE IF NOT EXISTS {t_subscriptions} (
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    desk_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('author', 'peer', 'specialist')),
                    subscribed_at {ts_type} NOT NULL,
                    PRIMARY KEY (thread_id, desk_id)
                )
                """.strip(),
                f"""
                CREATE TABLE IF NOT EXISTS {t_events} (
                    event_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES {t_threads}(thread_id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL CHECK (event_type IN ('memo_posted', 'peer_replied', 'revision_requested', 'cio_challenge', 'consensus_approved')),
                    target_desk_id TEXT,
                    round_num INTEGER NOT NULL DEFAULT 1,
                    payload_json {json_type},
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed')),
                    dedup_key TEXT UNIQUE,
                    error_message TEXT,
                    created_at {ts_type} NOT NULL,
                    processed_at {ts_type}
                )
                """.strip(),
                # v2 indexes
                f"CREATE INDEX IF NOT EXISTS idx_council_sessions_started_at ON {t_sessions} (started_at DESC)",
                f"CREATE INDEX IF NOT EXISTS idx_council_proposals_session ON {t_proposals} (session_id)",
                f"CREATE INDEX IF NOT EXISTS idx_council_critiques_proposal ON {t_critiques} (proposal_id)",
                f"CREATE INDEX IF NOT EXISTS idx_council_critiques_session ON {t_critiques} (session_id)",
                f"CREATE INDEX IF NOT EXISTS idx_council_votes_proposal ON {t_votes} (proposal_id)",
                f"CREATE INDEX IF NOT EXISTS idx_council_votes_session ON {t_votes} (session_id)",
                f"CREATE INDEX IF NOT EXISTS idx_policy_verdicts_proposal ON {t_verdicts} (proposal_id)",
                f"CREATE INDEX IF NOT EXISTS idx_policy_verdicts_session ON {t_verdicts} (session_id)",
                f"CREATE INDEX IF NOT EXISTS idx_execution_records_proposal ON {t_executions} (proposal_id)",
                f"CREATE INDEX IF NOT EXISTS idx_execution_records_session ON {t_executions} (session_id)",
                # v3 indexes
                f"CREATE INDEX IF NOT EXISTS idx_research_threads_status ON {t_threads} (status)",
                f"CREATE INDEX IF NOT EXISTS idx_research_threads_symbol ON {t_threads} (symbol)",
                f"CREATE INDEX IF NOT EXISTS idx_research_threads_session ON {t_threads} (session_id)",
                f"CREATE INDEX IF NOT EXISTS idx_research_threads_updated_at ON {t_threads} (updated_at DESC)",
                f"CREATE INDEX IF NOT EXISTS idx_memo_revisions_thread ON {t_revisions} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_thread_replies_thread ON {t_replies} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_research_citations_thread ON {t_citations} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_research_citations_symbol ON {t_citations} (symbol)",
                f"CREATE INDEX IF NOT EXISTS idx_desk_runs_thread ON {t_desk_runs} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_ic_memory_thread ON {t_ic_memory} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_ic_memory_symbol ON {t_ic_memory} (symbol)",
                f"CREATE INDEX IF NOT EXISTS idx_ic_memory_outcome ON {t_ic_memory} (outcome)",
                # v3.1 indexes
                f"CREATE INDEX IF NOT EXISTS idx_thread_subscriptions_thread ON {t_subscriptions} (thread_id)",
                f"CREATE INDEX IF NOT EXISTS idx_thread_events_status_created ON {t_events} (status, created_at)",
                f"CREATE INDEX IF NOT EXISTS idx_thread_events_thread_created ON {t_events} (thread_id, created_at)",
            ]
        )
        return stmts

    def init_schema(self) -> None:
        """Idempotently initialize the database schema and tables."""
        with self._transaction() as cur:
            for stmt in self.ddl_statements():
                cur.execute(stmt)

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def create_session(
        self,
        run_date: str,
        trigger_source: str = "manual",
        *,
        status: str = "running",
        snapshot: Any = None,
        summary: str | None = None,
        session_id: str | None = None,
        started_at: str | None = None,
    ) -> str:
        """Create a new council deliberation session and return its ID."""
        sid = session_id or str(uuid.uuid4())
        ts = started_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('council_sessions')}
                (id, run_date, status, trigger_source, snapshot_json, summary, started_at, completed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            sid,
            run_date,
            status,
            trigger_source,
            _to_json_str(snapshot),
            summary,
            ts,
            None,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return sid

    def complete_session(
        self,
        session_id: str,
        status: str,
        summary: str | None = None,
        *,
        completed_at: str | None = None,
    ) -> None:
        """Mark a session completed/failed with optional summary."""
        ts = completed_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            UPDATE {self._table('council_sessions')}
            SET status = ?, summary = ?, completed_at = ?
            WHERE id = ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (status, summary, ts, session_id))

    def save_proposal(
        self,
        session_id: str,
        agent_name: str,
        ticker: str,
        side: str,
        *,
        sleeve: str | None = None,
        instrument: str | None = None,
        thesis: str | None = None,
        entry_price: float | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        notional_usd: float | None = None,
        risk_usd: float | None = None,
        horizon: str | None = None,
        raw: Any = None,
        proposal_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist an agent trade proposal and return its ID."""
        pid = proposal_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('council_proposals')}
                (id, session_id, agent_name, ticker, side, sleeve, instrument, thesis,
                 entry_price, stop_price, target_price, notional_usd, risk_usd,
                 horizon, raw_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            pid,
            session_id,
            agent_name,
            ticker,
            side,
            sleeve,
            instrument,
            thesis,
            entry_price,
            stop_price,
            target_price,
            notional_usd,
            risk_usd,
            horizon,
            _to_json_str(raw),
            ts,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return pid

    def save_critique(
        self,
        session_id: str,
        proposal_id: str,
        reviewer_agent: str,
        critique_text: str,
        *,
        critique_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist a peer critique of a proposal and return its ID."""
        cid = critique_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('council_critiques')}
                (id, session_id, proposal_id, reviewer_agent, critique_text, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (cid, session_id, proposal_id, reviewer_agent, critique_text, ts))
        return cid

    def save_vote(
        self,
        session_id: str,
        proposal_id: str,
        voter_agent: str,
        verdict: str,
        *,
        confidence: float | None = None,
        rationale: str | None = None,
        vote_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist an agent vote (APPROVE, REVISE, or REJECT) and return its ID."""
        normalized_verdict = verdict.strip().upper()
        if normalized_verdict not in VALID_VOTE_VERDICTS:
            raise ValueError(
                f"Invalid vote verdict {verdict!r}; must be one of {sorted(VALID_VOTE_VERDICTS)}"
            )
        vid = vote_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('council_votes')}
                (id, session_id, proposal_id, voter_agent, verdict, confidence, rationale, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        with self._transaction() as cur:
            cur.execute(
                sql,
                (vid, session_id, proposal_id, voter_agent, normalized_verdict, confidence, rationale, ts),
            )
        return vid

    def save_policy_verdict(
        self,
        session_id: str,
        proposal_id: str,
        allowed: bool,
        *,
        kill_switch_level: str | None = None,
        size_multiplier: float | None = None,
        violations: Sequence[Any] | Any = None,
        consensus_approvals: int | None = None,
        consensus_total: int | None = None,
        verdict_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist a PolicyEngine verdict for a proposal and return its ID."""
        pvid = verdict_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        allowed_val: Any = bool(allowed) if self.backend == "postgres" else int(bool(allowed))
        violations_payload = list(violations) if isinstance(violations, (list, tuple)) else violations
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('policy_verdicts')}
                (id, session_id, proposal_id, allowed, kill_switch_level, size_multiplier,
                 violations_json, consensus_approvals, consensus_total, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        with self._transaction() as cur:
            cur.execute(
                sql,
                (
                    pvid,
                    session_id,
                    proposal_id,
                    allowed_val,
                    kill_switch_level,
                    size_multiplier,
                    _to_json_str(violations_payload),
                    consensus_approvals,
                    consensus_total,
                    ts,
                ),
            )
        return pvid

    def save_execution_record(
        self,
        session_id: str,
        proposal_id: str,
        ticker: str,
        side: str,
        *,
        dry_run: bool = True,
        status: str = "pending",
        review_payload: Any = None,
        place_payload: Any = None,
        error_message: str | None = None,
        record_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist a brokerage review/execution record and return its ID."""
        eid = record_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        dry_run_val: Any = bool(dry_run) if self.backend == "postgres" else int(bool(dry_run))
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('execution_records')}
                (id, session_id, proposal_id, ticker, side, dry_run, status,
                 review_payload_json, place_payload_json, error_message, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        with self._transaction() as cur:
            cur.execute(
                sql,
                (
                    eid,
                    session_id,
                    proposal_id,
                    ticker,
                    side,
                    dry_run_val,
                    status,
                    _to_json_str(review_payload),
                    _to_json_str(place_payload),
                    error_message,
                    ts,
                ),
            )
        return eid

    # ------------------------------------------------------------------
    # Query operations
    # ------------------------------------------------------------------

    @staticmethod
    def _hydrate_session(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_date": row["run_date"],
            "status": row["status"],
            "trigger_source": row["trigger_source"],
            "snapshot_json": _to_json_str(row["snapshot_json"]),
            "snapshot": _from_json(row["snapshot_json"]),
            "summary": row["summary"],
            "started_at": _normalize_ts(row["started_at"]),
            "completed_at": _normalize_ts(row["completed_at"]),
        }

    @staticmethod
    def _hydrate_proposal(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "agent_name": row["agent_name"],
            "ticker": row["ticker"],
            "side": row["side"],
            "sleeve": row["sleeve"],
            "instrument": row["instrument"],
            "thesis": row["thesis"],
            "entry_price": row["entry_price"],
            "stop_price": row["stop_price"],
            "target_price": row["target_price"],
            "notional_usd": row["notional_usd"],
            "risk_usd": row["risk_usd"],
            "horizon": row["horizon"],
            "raw_json": _to_json_str(row["raw_json"]),
            "raw": _from_json(row["raw_json"]),
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_critique(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "proposal_id": row["proposal_id"],
            "reviewer_agent": row["reviewer_agent"],
            "critique_text": row["critique_text"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_vote(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "proposal_id": row["proposal_id"],
            "voter_agent": row["voter_agent"],
            "verdict": row["verdict"],
            "confidence": row["confidence"],
            "rationale": row["rationale"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_policy_verdict(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "proposal_id": row["proposal_id"],
            "allowed": bool(row["allowed"]),
            "kill_switch_level": row["kill_switch_level"],
            "size_multiplier": row["size_multiplier"],
            "violations_json": _to_json_str(row["violations_json"]),
            "violations": _from_json(row["violations_json"]),
            "consensus_approvals": row["consensus_approvals"],
            "consensus_total": row["consensus_total"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_execution(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "proposal_id": row["proposal_id"],
            "ticker": row["ticker"],
            "side": row["side"],
            "dry_run": bool(row["dry_run"]),
            "status": row["status"],
            "review_payload_json": _to_json_str(row["review_payload_json"]),
            "review_payload": _from_json(row["review_payload_json"]),
            "place_payload_json": _to_json_str(row["place_payload_json"]),
            "place_payload": _from_json(row["place_payload_json"]),
            "error_message": row["error_message"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent council sessions ordered newest-first."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        sql = self._prepare_sql(
            f"""
            SELECT id, run_date, status, trigger_source, snapshot_json,
                   summary, started_at, completed_at
            FROM {self._table('council_sessions')}
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (limit,))
            rows = cur.fetchall()
            return [self._hydrate_session(_row_to_dict(cur, r)) for r in rows]

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        """Fetch a session with nested proposals, critiques, votes, policy_verdict, and execution_records."""
        sql_session = self._prepare_sql(
            f"""
            SELECT id, run_date, status, trigger_source, snapshot_json,
                   summary, started_at, completed_at
            FROM {self._table('council_sessions')}
            WHERE id = ?
            """
        )
        sql_proposals = self._prepare_sql(
            f"""
            SELECT id, session_id, agent_name, ticker, side, sleeve, instrument, thesis,
                   entry_price, stop_price, target_price, notional_usd, risk_usd,
                   horizon, raw_json, created_at
            FROM {self._table('council_proposals')}
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            """
        )
        sql_critiques = self._prepare_sql(
            f"""
            SELECT id, session_id, proposal_id, reviewer_agent, critique_text, created_at
            FROM {self._table('council_critiques')}
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            """
        )
        sql_votes = self._prepare_sql(
            f"""
            SELECT id, session_id, proposal_id, voter_agent, verdict, confidence, rationale, created_at
            FROM {self._table('council_votes')}
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            """
        )
        sql_verdicts = self._prepare_sql(
            f"""
            SELECT id, session_id, proposal_id, allowed, kill_switch_level, size_multiplier,
                   violations_json, consensus_approvals, consensus_total, created_at
            FROM {self._table('policy_verdicts')}
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            """
        )
        sql_executions = self._prepare_sql(
            f"""
            SELECT id, session_id, proposal_id, ticker, side, dry_run, status,
                   review_payload_json, place_payload_json, error_message, created_at
            FROM {self._table('execution_records')}
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            """
        )

        with self._transaction() as cur:
            cur.execute(sql_session, (session_id,))
            session_row = cur.fetchone()
            if session_row is None:
                return None
            session = self._hydrate_session(_row_to_dict(cur, session_row))

            cur.execute(sql_proposals, (session_id,))
            proposals = [self._hydrate_proposal(_row_to_dict(cur, r)) for r in cur.fetchall()]

            cur.execute(sql_critiques, (session_id,))
            critiques_by_prop: dict[str, list[dict[str, Any]]] = {}
            for r in cur.fetchall():
                c = self._hydrate_critique(_row_to_dict(cur, r))
                critiques_by_prop.setdefault(c["proposal_id"], []).append(c)

            cur.execute(sql_votes, (session_id,))
            votes_by_prop: dict[str, list[dict[str, Any]]] = {}
            for r in cur.fetchall():
                v = self._hydrate_vote(_row_to_dict(cur, r))
                votes_by_prop.setdefault(v["proposal_id"], []).append(v)

            cur.execute(sql_verdicts, (session_id,))
            verdict_by_prop: dict[str, dict[str, Any]] = {}
            for r in cur.fetchall():
                pv = self._hydrate_policy_verdict(_row_to_dict(cur, r))
                # Ordered ascending, so the latest verdict wins
                verdict_by_prop[pv["proposal_id"]] = pv

            cur.execute(sql_executions, (session_id,))
            execs_by_prop: dict[str, list[dict[str, Any]]] = {}
            for r in cur.fetchall():
                er = self._hydrate_execution(_row_to_dict(cur, r))
                execs_by_prop.setdefault(er["proposal_id"], []).append(er)

        for prop in proposals:
            pid = prop["id"]
            prop["critiques"] = critiques_by_prop.get(pid, [])
            prop["votes"] = votes_by_prop.get(pid, [])
            prop["policy_verdict"] = verdict_by_prop.get(pid)
            prop["execution_records"] = execs_by_prop.get(pid, [])

        session["proposals"] = proposals
        return session

    # ------------------------------------------------------------------
    # v3 Persistent Multi-Round IC Thread Store — Write operations
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_thread_status(status: str) -> str:
        if not isinstance(status, str):
            raise ValueError(
                f"Invalid thread status {status!r}; must be one of {sorted(THREAD_STATUSES)}"
            )
        normalized = status.strip().upper()
        if normalized not in THREAD_STATUSES:
            raise ValueError(
                f"Invalid thread status {status!r}; must be one of {sorted(THREAD_STATUSES)}"
            )
        return normalized

    @staticmethod
    def _validate_reply_verdict(verdict: str) -> str:
        if not isinstance(verdict, str):
            raise ValueError(
                f"Invalid reply verdict {verdict!r}; must be one of {sorted(REPLY_VERDICTS)}"
            )
        normalized = verdict.strip().upper()
        if normalized not in REPLY_VERDICTS:
            raise ValueError(
                f"Invalid reply verdict {verdict!r}; must be one of {sorted(REPLY_VERDICTS)}"
            )
        return normalized

    @staticmethod
    def _validate_memo_kind(memo_kind: str) -> str:
        if not isinstance(memo_kind, str):
            raise ValueError(
                f"Invalid memo kind {memo_kind!r}; must be one of {sorted(MEMO_KINDS)}"
            )
        normalized = memo_kind.strip().lower()
        if normalized not in MEMO_KINDS:
            raise ValueError(
                f"Invalid memo kind {memo_kind!r}; must be one of {sorted(MEMO_KINDS)}"
            )
        return normalized

    @staticmethod
    def _validate_ic_outcome(outcome: str) -> str:
        if not isinstance(outcome, str):
            raise ValueError(
                f"Invalid IC memory outcome {outcome!r}; must be one of {sorted(IC_MEMORY_OUTCOMES)}"
            )
        normalized = outcome.strip().upper()
        if normalized not in IC_MEMORY_OUTCOMES:
            raise ValueError(
                f"Invalid IC memory outcome {outcome!r}; must be one of {sorted(IC_MEMORY_OUTCOMES)}"
            )
        return normalized

    @staticmethod
    def _normalize_symbol(symbol: str | None) -> str | None:
        if symbol is None:
            return None
        cleaned = symbol.strip().upper()
        return cleaned or None

    def create_thread(
        self,
        title: str,
        originating_desk: str,
        *,
        memo_kind: str = "trade_pick",
        symbol: str | None = None,
        session_id: str | None = None,
        status: str = "OPEN",
        current_round: int = 1,
        latest_revision_id: str | None = None,
        policy_audit: Any = None,
        execution_audit: Any = None,
        thread_id: str | None = None,
        created_at: str | None = None,
        updated_at: str | None = None,
    ) -> str:
        """Create a new persistent v3 IC research thread and return its thread_id."""
        normalized_status = self._validate_thread_status(status)
        normalized_kind = self._validate_memo_kind(memo_kind)
        if current_round < 1:
            raise ValueError(f"current_round must be >= 1, got {current_round}")
        tid = thread_id or str(uuid.uuid4())
        created_ts = created_at or _utc_now_iso()
        updated_ts = updated_at or created_ts
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('research_threads')}
                (thread_id, session_id, title, symbol, memo_kind, originating_desk,
                 status, current_round, latest_revision_id, policy_audit_json,
                 execution_audit_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            tid,
            session_id,
            title,
            self._normalize_symbol(symbol),
            normalized_kind,
            originating_desk,
            normalized_status,
            current_round,
            latest_revision_id,
            _to_json_str(policy_audit),
            _to_json_str(execution_audit),
            created_ts,
            updated_ts,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return tid

    def update_thread_status(
        self,
        thread_id: str,
        status: str,
        *,
        current_round: int | None = None,
        latest_revision_id: str | None = None,
        policy_audit: Any = _UNSET,
        execution_audit: Any = _UNSET,
        updated_at: str | None = None,
    ) -> bool:
        """Update a research thread's status and optional round/revision/audit fields."""
        normalized_status = self._validate_thread_status(status)
        if current_round is not None and current_round < 1:
            raise ValueError(f"current_round must be >= 1, got {current_round}")
        ts = updated_at or _utc_now_iso()
        set_clauses = ["status = ?", "updated_at = ?"]
        params: list[Any] = [normalized_status, ts]
        if current_round is not None:
            set_clauses.append("current_round = ?")
            params.append(current_round)
        if latest_revision_id is not None:
            set_clauses.append("latest_revision_id = ?")
            params.append(latest_revision_id)
        if policy_audit is not _UNSET:
            set_clauses.append("policy_audit_json = ?")
            params.append(_to_json_str(policy_audit))
        if execution_audit is not _UNSET:
            set_clauses.append("execution_audit_json = ?")
            params.append(_to_json_str(execution_audit))
        params.append(thread_id)
        sql = self._prepare_sql(
            f"""
            UPDATE {self._table('research_threads')}
            SET {", ".join(set_clauses)}
            WHERE thread_id = ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, tuple(params))
            rowcount = getattr(cur, "rowcount", 1)
            return rowcount is None or rowcount > 0

    def save_memo_revision(
        self,
        thread_id: str,
        version_num: int,
        desk_id: str,
        thesis: str,
        *,
        memo_kind: str = "trade_pick",
        evidence: Any = None,
        trade_params: Any = None,
        bear_case: str | None = None,
        changes_summary: str | None = None,
        revision_id: str | None = None,
        created_at: str | None = None,
        update_thread: bool = True,
    ) -> str:
        """Persist a versioned memo revision and optionally advance thread.latest_revision_id."""
        if version_num < 1:
            raise ValueError(f"version_num must be >= 1, got {version_num}")
        normalized_kind = self._validate_memo_kind(memo_kind)
        rid = revision_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        sql_insert = self._prepare_sql(
            f"""
            INSERT INTO {self._table('memo_revisions')}
                (revision_id, thread_id, version_num, desk_id, memo_kind, thesis,
                 evidence_json, trade_params_json, bear_case, changes_summary, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params_insert = (
            rid,
            thread_id,
            version_num,
            desk_id,
            normalized_kind,
            thesis,
            _to_json_str(evidence),
            _to_json_str(trade_params),
            bear_case,
            changes_summary,
            ts,
        )
        with self._transaction() as cur:
            cur.execute(sql_insert, params_insert)
            if update_thread:
                sql_update = self._prepare_sql(
                    f"""
                    UPDATE {self._table('research_threads')}
                    SET latest_revision_id = ?, updated_at = ?
                    WHERE thread_id = ?
                    """
                )
                cur.execute(sql_update, (rid, ts, thread_id))
        return rid

    def save_research_citation(
        self,
        thread_id: str,
        tool: str,
        *,
        revision_id: str | None = None,
        reply_id: str | None = None,
        symbol: str | None = None,
        captured_at: str | None = None,
        key_metrics: Any = None,
        summary: str | None = None,
        citation_id: str | None = None,
    ) -> str:
        """Persist a research tool citation linked to a thread (and optional revision/reply)."""
        cid = citation_id or str(uuid.uuid4())
        ts = captured_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('research_citations')}
                (citation_id, thread_id, revision_id, reply_id, tool, symbol,
                 captured_at, key_metrics_json, summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            cid,
            thread_id,
            revision_id,
            reply_id,
            tool,
            self._normalize_symbol(symbol),
            ts,
            _to_json_str(key_metrics),
            summary,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return cid

    def save_desk_run(
        self,
        thread_id: str,
        round_num: int,
        logical_desk: str,
        physical_provider: str,
        *,
        failover_from: str | None = None,
        failover_reason: str | None = None,
        is_same_provider_subagent: bool = False,
        status: str = "completed",
        latency_ms: int | None = None,
        run_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist a desk execution run record, including provider failover metadata."""
        if round_num < 1:
            raise ValueError(f"round_num must be >= 1, got {round_num}")
        rid = run_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        subagent_val: Any = (
            bool(is_same_provider_subagent)
            if self.backend == "postgres"
            else int(bool(is_same_provider_subagent))
        )
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('desk_runs')}
                (run_id, thread_id, round_num, logical_desk, physical_provider,
                 failover_from, failover_reason, is_same_provider_subagent,
                 status, latency_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            rid,
            thread_id,
            round_num,
            logical_desk,
            physical_provider,
            failover_from,
            failover_reason,
            subagent_val,
            status,
            latency_ms,
            ts,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return rid

    def save_thread_reply(
        self,
        thread_id: str,
        round_num: int,
        desk_id: str,
        verdict: str,
        *,
        revision_id: str | None = None,
        confidence: float | None = None,
        rationale: str | None = None,
        gaps: Sequence[Any] | Any = None,
        reply_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist a peer/CIO reply and verdict on a research thread."""
        if round_num < 1:
            raise ValueError(f"round_num must be >= 1, got {round_num}")
        normalized_verdict = self._validate_reply_verdict(verdict)
        rid = reply_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        gaps_payload = list(gaps) if isinstance(gaps, (list, tuple)) else gaps
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('thread_replies')}
                (reply_id, thread_id, revision_id, round_num, desk_id, verdict,
                 confidence, rationale, gaps_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            rid,
            thread_id,
            revision_id,
            round_num,
            desk_id,
            normalized_verdict,
            confidence,
            rationale,
            _to_json_str(gaps_payload),
            ts,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return rid

    def save_ic_memory(
        self,
        outcome: str,
        summary: str,
        *,
        thread_id: str | None = None,
        symbol: str | None = None,
        strategy_name: str | None = None,
        pnl_usd: float | None = None,
        lessons: Sequence[Any] | Any = None,
        tags: Sequence[Any] | Any = None,
        memory_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Persist an institutional IC memory entry (WIN, LOSS, KILLED, or LESSON)."""
        normalized_outcome = self._validate_ic_outcome(outcome)
        mid = memory_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        lessons_payload = list(lessons) if isinstance(lessons, (list, tuple)) else lessons
        tags_payload = list(tags) if isinstance(tags, (list, tuple)) else tags
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('ic_memory')}
                (memory_id, thread_id, symbol, strategy_name, outcome, pnl_usd,
                 summary, lessons_json, tags_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        params = (
            mid,
            thread_id,
            self._normalize_symbol(symbol),
            strategy_name,
            normalized_outcome,
            pnl_usd,
            summary,
            _to_json_str(lessons_payload),
            _to_json_str(tags_payload),
            ts,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
        return mid

    # ------------------------------------------------------------------
    # v3 Persistent Multi-Round IC Thread Store — Query operations
    # ------------------------------------------------------------------

    @staticmethod
    def _hydrate_thread(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "thread_id": row["thread_id"],
            "session_id": row["session_id"],
            "title": row["title"],
            "symbol": row["symbol"],
            "memo_kind": row["memo_kind"],
            "originating_desk": row["originating_desk"],
            "status": row["status"],
            "current_round": row["current_round"],
            "latest_revision_id": row["latest_revision_id"],
            "policy_audit_json": _to_json_str(row["policy_audit_json"]),
            "policy_audit": _from_json(row["policy_audit_json"]),
            "execution_audit_json": _to_json_str(row["execution_audit_json"]),
            "execution_audit": _from_json(row["execution_audit_json"]),
            "created_at": _normalize_ts(row["created_at"]),
            "updated_at": _normalize_ts(row["updated_at"]),
        }

    @staticmethod
    def _hydrate_memo_revision(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "revision_id": row["revision_id"],
            "thread_id": row["thread_id"],
            "version_num": row["version_num"],
            "desk_id": row["desk_id"],
            "memo_kind": row["memo_kind"],
            "thesis": row["thesis"],
            "evidence_json": _to_json_str(row["evidence_json"]),
            "evidence": _from_json(row["evidence_json"]),
            "trade_params_json": _to_json_str(row["trade_params_json"]),
            "trade_params": _from_json(row["trade_params_json"]),
            "bear_case": row["bear_case"],
            "changes_summary": row["changes_summary"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_research_citation(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "citation_id": row["citation_id"],
            "thread_id": row["thread_id"],
            "revision_id": row["revision_id"],
            "reply_id": row["reply_id"],
            "tool": row["tool"],
            "symbol": row["symbol"],
            "captured_at": _normalize_ts(row["captured_at"]),
            "key_metrics_json": _to_json_str(row["key_metrics_json"]),
            "key_metrics": _from_json(row["key_metrics_json"]),
            "summary": row["summary"],
        }

    @staticmethod
    def _hydrate_desk_run(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "thread_id": row["thread_id"],
            "round_num": row["round_num"],
            "logical_desk": row["logical_desk"],
            "physical_provider": row["physical_provider"],
            "failover_from": row["failover_from"],
            "failover_reason": row["failover_reason"],
            "is_same_provider_subagent": bool(row["is_same_provider_subagent"]),
            "status": row["status"],
            "latency_ms": row["latency_ms"],
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_thread_reply(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "reply_id": row["reply_id"],
            "thread_id": row["thread_id"],
            "revision_id": row["revision_id"],
            "round_num": row["round_num"],
            "desk_id": row["desk_id"],
            "verdict": row["verdict"],
            "confidence": row["confidence"],
            "rationale": row["rationale"],
            "gaps_json": _to_json_str(row["gaps_json"]),
            "gaps": _from_json(row["gaps_json"]),
            "created_at": _normalize_ts(row["created_at"]),
        }

    @staticmethod
    def _hydrate_ic_memory(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "memory_id": row["memory_id"],
            "thread_id": row["thread_id"],
            "symbol": row["symbol"],
            "strategy_name": row["strategy_name"],
            "outcome": row["outcome"],
            "pnl_usd": row["pnl_usd"],
            "summary": row["summary"],
            "lessons_json": _to_json_str(row["lessons_json"]),
            "lessons": _from_json(row["lessons_json"]),
            "tags_json": _to_json_str(row["tags_json"]),
            "tags": _from_json(row["tags_json"]),
            "created_at": _normalize_ts(row["created_at"]),
        }

    def list_threads(
        self,
        status: str | None = None,
        limit: int = 50,
        *,
        symbol: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List research threads ordered most-recently-updated first."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        where_clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            where_clauses.append("status = ?")
            params.append(self._validate_thread_status(status))
        if symbol is not None:
            where_clauses.append("symbol = ?")
            params.append(self._normalize_symbol(symbol))
        if session_id is not None:
            where_clauses.append("session_id = ?")
            params.append(session_id)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        params.append(limit)
        sql = self._prepare_sql(
            f"""
            SELECT thread_id, session_id, title, symbol, memo_kind, originating_desk,
                   status, current_round, latest_revision_id, policy_audit_json,
                   execution_audit_json, created_at, updated_at
            FROM {self._table('research_threads')}
            {where_sql}
            ORDER BY updated_at DESC, created_at DESC, thread_id DESC
            LIMIT ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            return [self._hydrate_thread(_row_to_dict(cur, r)) for r in rows]

    def get_thread_detail(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch a research thread with nested revisions, replies, citations, and desk_runs."""
        sql_thread = self._prepare_sql(
            f"""
            SELECT thread_id, session_id, title, symbol, memo_kind, originating_desk,
                   status, current_round, latest_revision_id, policy_audit_json,
                   execution_audit_json, created_at, updated_at
            FROM {self._table('research_threads')}
            WHERE thread_id = ?
            """
        )
        sql_revisions = self._prepare_sql(
            f"""
            SELECT revision_id, thread_id, version_num, desk_id, memo_kind, thesis,
                   evidence_json, trade_params_json, bear_case, changes_summary, created_at
            FROM {self._table('memo_revisions')}
            WHERE thread_id = ?
            ORDER BY version_num ASC, created_at ASC, revision_id ASC
            """
        )
        sql_replies = self._prepare_sql(
            f"""
            SELECT reply_id, thread_id, revision_id, round_num, desk_id, verdict,
                   confidence, rationale, gaps_json, created_at
            FROM {self._table('thread_replies')}
            WHERE thread_id = ?
            ORDER BY round_num ASC, created_at ASC, reply_id ASC
            """
        )
        sql_citations = self._prepare_sql(
            f"""
            SELECT citation_id, thread_id, revision_id, reply_id, tool, symbol,
                   captured_at, key_metrics_json, summary
            FROM {self._table('research_citations')}
            WHERE thread_id = ?
            ORDER BY captured_at ASC, citation_id ASC
            """
        )
        sql_desk_runs = self._prepare_sql(
            f"""
            SELECT run_id, thread_id, round_num, logical_desk, physical_provider,
                   failover_from, failover_reason, is_same_provider_subagent,
                   status, latency_ms, created_at
            FROM {self._table('desk_runs')}
            WHERE thread_id = ?
            ORDER BY round_num ASC, created_at ASC, run_id ASC
            """
        )

        with self._transaction() as cur:
            cur.execute(sql_thread, (thread_id,))
            thread_row = cur.fetchone()
            if thread_row is None:
                return None
            thread = self._hydrate_thread(_row_to_dict(cur, thread_row))

            cur.execute(sql_revisions, (thread_id,))
            revisions = [self._hydrate_memo_revision(_row_to_dict(cur, r)) for r in cur.fetchall()]

            cur.execute(sql_replies, (thread_id,))
            replies = [self._hydrate_thread_reply(_row_to_dict(cur, r)) for r in cur.fetchall()]

            cur.execute(sql_citations, (thread_id,))
            citations = [
                self._hydrate_research_citation(_row_to_dict(cur, r)) for r in cur.fetchall()
            ]

            cur.execute(sql_desk_runs, (thread_id,))
            desk_runs = [self._hydrate_desk_run(_row_to_dict(cur, r)) for r in cur.fetchall()]

            sql_subscriptions = self._prepare_sql(
                f"""
                SELECT thread_id, desk_id, role, subscribed_at
                FROM {self._table('thread_subscriptions')}
                WHERE thread_id = ?
                ORDER BY subscribed_at ASC, desk_id ASC
                """
            )
            cur.execute(sql_subscriptions, (thread_id,))
            subscriptions = [
                self._hydrate_thread_subscription(_row_to_dict(cur, r)) for r in cur.fetchall()
            ]

            sql_events = self._prepare_sql(
                f"""
                SELECT event_id, thread_id, event_type, target_desk_id, round_num,
                       payload_json, status, dedup_key, error_message, created_at, processed_at
                FROM {self._table('thread_events')}
                WHERE thread_id = ?
                ORDER BY created_at ASC, event_id ASC
                """
            )
            cur.execute(sql_events, (thread_id,))
            events = [self._hydrate_thread_event(_row_to_dict(cur, r)) for r in cur.fetchall()]

        thread["revisions"] = revisions
        thread["replies"] = replies
        thread["citations"] = citations
        thread["desk_runs"] = desk_runs
        thread["subscriptions"] = subscriptions
        thread["events"] = events
        return thread

    def query_ic_memory(
        self,
        *,
        symbol: str | None = None,
        strategy_name: str | None = None,
        outcome: str | None = None,
        tag: str | None = None,
        thread_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query institutional IC memory with optional symbol, strategy, outcome, tag, and thread filters."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        where_clauses: list[str] = []
        params: list[Any] = []
        if symbol is not None:
            where_clauses.append("symbol = ?")
            params.append(self._normalize_symbol(symbol))
        if strategy_name is not None:
            where_clauses.append("strategy_name = ?")
            params.append(strategy_name)
        if outcome is not None:
            where_clauses.append("outcome = ?")
            params.append(self._validate_ic_outcome(outcome))
        if thread_id is not None:
            where_clauses.append("thread_id = ?")
            params.append(thread_id)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        limit_sql = ""
        if tag is None:
            limit_sql = "LIMIT ?"
            params.append(limit)

        sql = self._prepare_sql(
            f"""
            SELECT memory_id, thread_id, symbol, strategy_name, outcome, pnl_usd,
                   summary, lessons_json, tags_json, created_at
            FROM {self._table('ic_memory')}
            {where_sql}
            ORDER BY created_at DESC, memory_id DESC
            {limit_sql}
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, tuple(params))
            rows = [self._hydrate_ic_memory(_row_to_dict(cur, r)) for r in cur.fetchall()]

        if tag is not None:
            needle = tag.strip().lower()
            filtered = [
                row
                for row in rows
                if isinstance(row["tags"], list)
                and any(isinstance(t, str) and t.strip().lower() == needle for t in row["tags"])
            ]
            return filtered[:limit]
        return rows

    # ------------------------------------------------------------------
    # v3.1 Thread Subscriptions & Event Queue
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_subscription_role(role: str) -> str:
        if not isinstance(role, str):
            raise ValueError(
                f"Invalid subscription role {role!r}; must be one of {sorted(SUBSCRIPTION_ROLES)}"
            )
        normalized = role.strip().lower()
        if normalized not in SUBSCRIPTION_ROLES:
            raise ValueError(
                f"Invalid subscription role {role!r}; must be one of {sorted(SUBSCRIPTION_ROLES)}"
            )
        return normalized

    @staticmethod
    def _validate_thread_event_type(event_type: str) -> str:
        if not isinstance(event_type, str):
            raise ValueError(
                f"Invalid thread event type {event_type!r}; must be one of {sorted(THREAD_EVENT_TYPES)}"
            )
        normalized = event_type.strip().lower()
        if normalized not in THREAD_EVENT_TYPES:
            raise ValueError(
                f"Invalid thread event type {event_type!r}; must be one of {sorted(THREAD_EVENT_TYPES)}"
            )
        return normalized

    @staticmethod
    def _validate_thread_event_status(status: str) -> str:
        if not isinstance(status, str):
            raise ValueError(
                f"Invalid thread event status {status!r}; must be one of {sorted(THREAD_EVENT_STATUSES)}"
            )
        normalized = status.strip().lower()
        if normalized not in THREAD_EVENT_STATUSES:
            raise ValueError(
                f"Invalid thread event status {status!r}; must be one of {sorted(THREAD_EVENT_STATUSES)}"
            )
        return normalized

    @staticmethod
    def _hydrate_thread_subscription(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "thread_id": row["thread_id"],
            "desk_id": row["desk_id"],
            "role": row["role"],
            "subscribed_at": _normalize_ts(row["subscribed_at"]),
        }

    @staticmethod
    def _hydrate_thread_event(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "thread_id": row["thread_id"],
            "event_type": row["event_type"],
            "target_desk_id": row["target_desk_id"],
            "round_num": row["round_num"],
            "payload_json": _to_json_str(row["payload_json"]),
            "payload": _from_json(row["payload_json"]),
            "status": row["status"],
            "dedup_key": row["dedup_key"],
            "error_message": row["error_message"],
            "created_at": _normalize_ts(row["created_at"]),
            "processed_at": _normalize_ts(row["processed_at"]),
        }

    def subscribe_desks_to_thread(
        self,
        thread_id: str,
        subscriptions: Sequence[tuple[str, str] | Mapping[str, str]],
        *,
        subscribed_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Idempotently subscribe desks to a research thread and return current subscriptions."""
        parsed: list[tuple[str, str]] = []
        for item in subscriptions:
            if isinstance(item, Mapping):
                desk_id = item.get("desk_id")
                role = item.get("role")
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                desk_id, role = item
            else:
                raise ValueError(
                    f"Subscription entry must be a (desk_id, role) tuple or mapping, got {item!r}"
                )
            if not isinstance(desk_id, str) or not desk_id.strip():
                raise ValueError(f"Invalid desk_id in subscription: {desk_id!r}")
            normalized_role = self._validate_subscription_role(role)  # type: ignore[arg-type]
            parsed.append((desk_id.strip(), normalized_role))

        ts = subscribed_at or _utc_now_iso()
        t_subscriptions = self._table("thread_subscriptions")
        if self.backend == "postgres":
            sql_insert = self._prepare_sql(
                f"""
                INSERT INTO {t_subscriptions}
                    (thread_id, desk_id, role, subscribed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (thread_id, desk_id) DO NOTHING
                """
            )
        else:
            sql_insert = self._prepare_sql(
                f"""
                INSERT OR IGNORE INTO {t_subscriptions}
                    (thread_id, desk_id, role, subscribed_at)
                VALUES (?, ?, ?, ?)
                """
            )
        sql_list = self._prepare_sql(
            f"""
            SELECT thread_id, desk_id, role, subscribed_at
            FROM {t_subscriptions}
            WHERE thread_id = ?
            ORDER BY subscribed_at ASC, desk_id ASC
            """
        )

        with self._transaction() as cur:
            for desk_id, role in parsed:
                cur.execute(sql_insert, (thread_id, desk_id, role, ts))
            cur.execute(sql_list, (thread_id,))
            rows = cur.fetchall()
            return [self._hydrate_thread_subscription(_row_to_dict(cur, r)) for r in rows]

    def list_thread_subscriptions(self, thread_id: str) -> list[dict[str, Any]]:
        """List all desk subscriptions for a research thread."""
        sql = self._prepare_sql(
            f"""
            SELECT thread_id, desk_id, role, subscribed_at
            FROM {self._table('thread_subscriptions')}
            WHERE thread_id = ?
            ORDER BY subscribed_at ASC, desk_id ASC
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (thread_id,))
            rows = cur.fetchall()
            return [self._hydrate_thread_subscription(_row_to_dict(cur, r)) for r in rows]

    def enqueue_thread_event(
        self,
        *,
        thread_id: str,
        event_type: str,
        target_desk_id: str | None = None,
        round_num: int = 1,
        payload: Mapping[str, Any] | None = None,
        dedup_key: str | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> str | None:
        """Idempotently enqueue a thread event on dedup_key.

        Returns the newly created ``event_id``, or ``None`` if an event with the
        same ``dedup_key`` already exists.
        """
        normalized_type = self._validate_thread_event_type(event_type)
        if round_num < 1:
            raise ValueError(f"round_num must be >= 1, got {round_num}")
        eid = event_id or str(uuid.uuid4())
        ts = created_at or _utc_now_iso()
        payload_obj = dict(payload) if isinstance(payload, Mapping) else payload
        sql = self._prepare_sql(
            f"""
            INSERT INTO {self._table('thread_events')}
                (event_id, thread_id, event_type, target_desk_id, round_num,
                 payload_json, status, dedup_key, error_message, created_at, processed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (dedup_key) DO NOTHING
            """
        )
        params = (
            eid,
            thread_id,
            normalized_type,
            target_desk_id,
            round_num,
            _to_json_str(payload_obj),
            "pending",
            dedup_key,
            None,
            ts,
            None,
        )
        with self._transaction() as cur:
            cur.execute(sql, params)
            rowcount = getattr(cur, "rowcount", 1)
            if rowcount == 0:
                return None
        return eid

    def claim_next_thread_events(self, limit: int = 10) -> list[dict[str, Any]]:
        """Atomically claim up to ``limit`` oldest pending events as ``processing``."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        if limit == 0:
            return []

        t_events = self._table("thread_events")
        if self.backend == "postgres":
            sql = self._prepare_sql(
                f"""
                WITH next_events AS (
                    SELECT event_id
                    FROM {t_events}
                    WHERE status = 'pending'
                    ORDER BY created_at ASC, event_id ASC
                    LIMIT ?
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE {t_events} AS e
                SET status = 'processing'
                FROM next_events
                WHERE e.event_id = next_events.event_id
                RETURNING e.event_id, e.thread_id, e.event_type, e.target_desk_id, e.round_num,
                          e.payload_json, e.status, e.dedup_key, e.error_message,
                          e.created_at, e.processed_at
                """
            )
        else:
            sql = self._prepare_sql(
                f"""
                UPDATE {t_events}
                SET status = 'processing'
                WHERE event_id IN (
                    SELECT event_id
                    FROM {t_events}
                    WHERE status = 'pending'
                    ORDER BY created_at ASC, event_id ASC
                    LIMIT ?
                )
                RETURNING event_id, thread_id, event_type, target_desk_id, round_num,
                          payload_json, status, dedup_key, error_message,
                          created_at, processed_at
                """
            )

        with self._transaction() as cur:
            cur.execute(sql, (limit,))
            rows = cur.fetchall()
            claimed = [self._hydrate_thread_event(_row_to_dict(cur, r)) for r in rows]

        claimed.sort(key=lambda e: (e["created_at"] or "", e["event_id"]))
        return claimed

    def complete_thread_event(
        self,
        event_id: str,
        *,
        processed_at: str | None = None,
    ) -> bool:
        """Mark a thread event as ``done`` with ``processed_at`` timestamp."""
        ts = processed_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            UPDATE {self._table('thread_events')}
            SET status = 'done', processed_at = ?
            WHERE event_id = ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (ts, event_id))
            rowcount = getattr(cur, "rowcount", 1)
            return rowcount is None or rowcount > 0

    def fail_thread_event(
        self,
        event_id: str,
        error_message: str | None = None,
        *,
        processed_at: str | None = None,
    ) -> bool:
        """Mark a thread event as ``failed`` with optional ``error_message`` and ``processed_at``."""
        ts = processed_at or _utc_now_iso()
        sql = self._prepare_sql(
            f"""
            UPDATE {self._table('thread_events')}
            SET status = 'failed', error_message = ?, processed_at = ?
            WHERE event_id = ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, (error_message, ts, event_id))
            rowcount = getattr(cur, "rowcount", 1)
            return rowcount is None or rowcount > 0

    def list_thread_events(
        self,
        thread_id: str,
        *,
        statuses: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List events for a research thread, optionally filtered by status."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        where_clauses = ["thread_id = ?"]
        params: list[Any] = [thread_id]

        if statuses is not None:
            if isinstance(statuses, str):
                normalized_statuses = [self._validate_thread_event_status(statuses)]
            else:
                normalized_statuses = [self._validate_thread_event_status(s) for s in statuses]
            if not normalized_statuses:
                return []
            placeholders = ", ".join("?" for _ in normalized_statuses)
            where_clauses.append(f"status IN ({placeholders})")
            params.extend(normalized_statuses)

        params.append(limit)
        sql = self._prepare_sql(
            f"""
            SELECT event_id, thread_id, event_type, target_desk_id, round_num,
                   payload_json, status, dedup_key, error_message, created_at, processed_at
            FROM {self._table('thread_events')}
            WHERE {' AND '.join(where_clauses)}
            ORDER BY created_at ASC, event_id ASC
            LIMIT ?
            """
        )
        with self._transaction() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            return [self._hydrate_thread_event(_row_to_dict(cur, r)) for r in rows]


__all__ = [
    "CouncilStore",
    "IC_MEMORY_OUTCOMES",
    "MEMO_KINDS",
    "REPLY_VERDICTS",
    "SUBSCRIPTION_ROLES",
    "THREAD_EVENT_STATUSES",
    "THREAD_EVENT_TYPES",
    "THREAD_STATUSES",
    "VALID_VOTE_VERDICTS",
]
