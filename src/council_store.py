"""Unified Postgres (psycopg v3) and SQLite persistence store for Trading Council v2.

Stores 3-agent deliberation sessions, proposals, peer critiques, votes,
deterministic PolicyEngine verdicts, and Robinhood execution records.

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
from typing import Any, Callable, Iterator, Sequence

VALID_VOTE_VERDICTS = frozenset({"APPROVE", "REVISE", "REJECT"})
_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_POSTGRES_PREFIXES = ("postgresql://", "postgres://", "postgresql+psycopg://")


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
            self.backend = "postgres"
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
            self.backend = "sqlite"
            self._pg_dsn = ""
            self._sqlite_path = _parse_sqlite_path(dsn)
        else:
            raise ValueError(f"Unsupported database DSN scheme: {dsn!r}")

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

        if self.backend == "postgres":
            json_type = "JSONB"
            bool_type = "BOOLEAN"
            float_type = "DOUBLE PRECISION"
            ts_type = "TIMESTAMPTZ"
        else:
            json_type = "TEXT"
            bool_type = "INTEGER"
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


__all__ = [
    "CouncilStore",
    "VALID_VOTE_VERDICTS",
]
