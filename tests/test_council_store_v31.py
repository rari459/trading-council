"""Unit tests for Trading Council v3.1 thread event queue & subscription store."""

from __future__ import annotations

from typing import Any

import pytest

from src.council_store import (
    CouncilStore,
    SUBSCRIPTION_ROLES,
    THREAD_EVENT_STATUSES,
    THREAD_EVENT_TYPES,
)


class _FakePgCursor:
    def __init__(
        self,
        log: list[tuple[str, Any]],
        *,
        rows: list[tuple[Any, ...]] | None = None,
        description: list[tuple[str]] | None = None,
        rowcount: int = 1,
    ) -> None:
        self._log = log
        self.description = description
        self._rows = list(rows) if rows is not None else []
        self.rowcount = rowcount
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
    def __init__(
        self,
        *,
        rows: list[tuple[Any, ...]] | None = None,
        description: list[tuple[str]] | None = None,
        rowcount: int = 1,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self._rows = rows
        self._description = description
        self._rowcount = rowcount

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(
            self.executed,
            rows=self._rows,
            description=self._description,
            rowcount=self._rowcount,
        )

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class TestV31ConstantsAndValidation:
    def test_constants_match_v31_contract(self) -> None:
        assert SUBSCRIPTION_ROLES == frozenset({"author", "peer", "specialist"})
        assert THREAD_EVENT_TYPES == frozenset(
            {
                "memo_posted",
                "peer_replied",
                "revision_requested",
                "cio_challenge",
                "consensus_approved",
            }
        )
        assert THREAD_EVENT_STATUSES == frozenset({"pending", "processing", "done", "failed"})

    def test_validation_rejects_invalid_roles_events_and_limits(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            tid = store.create_thread("Validation thread", "macro_catalyst", symbol="NVDA")

            with pytest.raises(ValueError, match="Invalid subscription role"):
                store.subscribe_desks_to_thread(
                    tid,
                    [("macro_catalyst", "author"), ("risk_red_team", "observer")],
                )
            # Atomic validation: nothing inserted when any entry is invalid
            assert store.list_thread_subscriptions(tid) == []

            with pytest.raises(ValueError, match="Invalid desk_id"):
                store.subscribe_desks_to_thread(tid, [("", "peer")])

            with pytest.raises(ValueError, match="Invalid thread event type"):
                store.enqueue_thread_event(thread_id=tid, event_type="unknown_event")

            with pytest.raises(ValueError, match="round_num"):
                store.enqueue_thread_event(
                    thread_id=tid,
                    event_type="memo_posted",
                    round_num=0,
                )

            with pytest.raises(ValueError, match="limit"):
                store.claim_next_thread_events(limit=-1)

            with pytest.raises(ValueError, match="limit"):
                store.list_thread_events(tid, limit=-1)

            with pytest.raises(ValueError, match="Invalid thread event status"):
                store.list_thread_events(tid, statuses=["bogus"])


class TestV31SQLiteEndToEnd:
    def test_subscribe_desks_idempotency_and_listing(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            tid = store.create_thread("NVDA breakout", "macro_catalyst", symbol="NVDA")

            subs1 = store.subscribe_desks_to_thread(
                tid,
                [
                    ("macro_catalyst", "AUTHOR"),
                    {"desk_id": "risk_red_team", "role": "peer"},
                ],
                subscribed_at="2026-12-31T01:00:00+00:00",
            )
            assert [(s["desk_id"], s["role"]) for s in subs1] == [
                ("macro_catalyst", "author"),
                ("risk_red_team", "peer"),
            ]

            # Re-subscribing existing (thread_id, desk_id) is a no-op; new desk is added
            subs2 = store.subscribe_desks_to_thread(
                tid,
                [
                    ("macro_catalyst", "peer"),  # ignored, keeps original 'author' role
                    {"desk_id": "options_structure", "role": "specialist"},
                ],
                subscribed_at="2026-12-31T01:05:00+00:00",
            )
            assert [(s["desk_id"], s["role"]) for s in subs2] == [
                ("macro_catalyst", "author"),
                ("risk_red_team", "peer"),
                ("options_structure", "specialist"),
            ]
            assert store.list_thread_subscriptions(tid) == subs2

    def test_enqueue_dedup_key_idempotency_and_null_dedup(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            tid = store.create_thread("MSFT thesis", "fundamental_balance_sheet", symbol="MSFT")

            e1 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="memo_posted",
                target_desk_id="risk_red_team",
                round_num=1,
                payload={"revision_id": "rev-1", "version_num": 1},
                dedup_key="memo_posted:rev-1:risk_red_team",
                created_at="2026-12-31T02:00:00+00:00",
            )
            assert e1 is not None

            # Duplicate dedup_key returns None without inserting a second row
            dup = store.enqueue_thread_event(
                thread_id=tid,
                event_type="memo_posted",
                target_desk_id="risk_red_team",
                round_num=1,
                payload={"revision_id": "rev-1", "version_num": 1},
                dedup_key="memo_posted:rev-1:risk_red_team",
                created_at="2026-12-31T02:00:05+00:00",
            )
            assert dup is None

            # Events with dedup_key=None do not collide with each other
            e2 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="cio_challenge",
                payload={"note": "Check valuation multiple"},
                dedup_key=None,
                created_at="2026-12-31T02:01:00+00:00",
            )
            e3 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="cio_challenge",
                payload={"note": "Check capex guidance"},
                dedup_key=None,
                created_at="2026-12-31T02:02:00+00:00",
            )
            assert e2 is not None and e3 is not None and e2 != e3

            events = store.list_thread_events(tid)
            assert [e["event_id"] for e in events] == [e1, e2, e3]

    def test_claim_complete_fail_list_and_thread_detail_hydration(self) -> None:
        with CouncilStore(":memory:") as store:
            store.init_schema()
            tid = store.create_thread("AAPL earnings setup", "quant_technicals", symbol="AAPL")
            store.subscribe_desks_to_thread(
                tid,
                [
                    ("quant_technicals", "author"),
                    ("risk_red_team", "peer"),
                ],
                subscribed_at="2026-12-31T03:00:00+00:00",
            )
            rev_id = store.save_memo_revision(
                tid,
                version_num=1,
                desk_id="quant_technicals",
                thesis="AAPL support bounce above 50d SMA.",
                created_at="2026-12-31T03:01:00+00:00",
            )

            e1 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="memo_posted",
                target_desk_id="risk_red_team",
                round_num=1,
                payload={"revision_id": rev_id},
                dedup_key=f"memo:{rev_id}:risk_red_team",
                created_at="2026-12-31T03:01:10+00:00",
            )
            e2 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="peer_replied",
                target_desk_id="quant_technicals",
                round_num=1,
                payload={"verdict": "REVISE", "gaps": ["Tighten stop"]},
                dedup_key=f"reply:{tid}:r1:risk_red_team",
                created_at="2026-12-31T03:02:00+00:00",
            )
            e3 = store.enqueue_thread_event(
                thread_id=tid,
                event_type="consensus_approved",
                target_desk_id=None,
                round_num=2,
                payload={"approvals": 3},
                dedup_key=f"consensus:{tid}:r2",
                created_at="2026-12-31T03:03:00+00:00",
            )
            assert e1 and e2 and e3

            assert store.claim_next_thread_events(limit=0) == []

            # Claim oldest 2 events atomically
            batch1 = store.claim_next_thread_events(limit=2)
            assert [e["event_id"] for e in batch1] == [e1, e2]
            assert all(e["status"] == "processing" for e in batch1)
            assert batch1[0]["payload"] == {"revision_id": rev_id}
            assert batch1[1]["payload"] == {"verdict": "REVISE", "gaps": ["Tighten stop"]}

            # Claim remaining 1 event
            batch2 = store.claim_next_thread_events(limit=5)
            assert [e["event_id"] for e in batch2] == [e3]
            assert batch2[0]["status"] == "processing"

            # Subsequent claim returns empty while all events are processing
            assert store.claim_next_thread_events(limit=10) == []

            # Complete e1, fail e2, leave e3 processing
            assert (
                store.complete_thread_event(e1, processed_at="2026-12-31T03:01:20+00:00") is True
            )
            assert store.complete_thread_event("nonexistent-event") is False

            assert (
                store.fail_thread_event(
                    e2,
                    "provider timeout",
                    processed_at="2026-12-31T03:02:15+00:00",
                )
                is True
            )
            assert store.fail_thread_event("nonexistent-event", "err") is False

            # Status filtering on list_thread_events
            done_events = store.list_thread_events(tid, statuses=["done"])
            assert [e["event_id"] for e in done_events] == [e1]
            assert done_events[0]["processed_at"] == "2026-12-31T03:01:20+00:00"

            failed_events = store.list_thread_events(tid, statuses=["failed"])
            assert [e["event_id"] for e in failed_events] == [e2]
            assert failed_events[0]["error_message"] == "provider timeout"
            assert failed_events[0]["processed_at"] == "2026-12-31T03:02:15+00:00"

            active_or_done = store.list_thread_events(tid, statuses=["processing", "done"])
            assert [e["event_id"] for e in active_or_done] == [e1, e3]
            assert store.list_thread_events(tid, statuses=[]) == []
            assert len(store.list_thread_events(tid, limit=2)) == 2

            # get_thread_detail includes subscriptions and events while preserving v3 keys
            detail = store.get_thread_detail(tid)
            assert detail is not None
            assert detail["thread_id"] == tid
            assert [r["revision_id"] for r in detail["revisions"]] == [rev_id]
            assert detail["replies"] == []
            assert detail["citations"] == []
            assert detail["desk_runs"] == []
            assert [(s["desk_id"], s["role"]) for s in detail["subscriptions"]] == [
                ("quant_technicals", "author"),
                ("risk_red_team", "peer"),
            ]
            assert [e["event_id"] for e in detail["events"]] == [e1, e2, e3]
            assert [e["status"] for e in detail["events"]] == ["done", "failed", "processing"]


class TestV31PostgresDDLAndQueries:
    def test_postgres_ddl_includes_v31_tables_unique_dedup_and_indexes(self) -> None:
        store = CouncilStore(
            dsn="postgresql://neuros:secret@localhost:5432/neuros",
            backend="postgres",
            schema="trading_council",
        )
        stmts = store.ddl_statements()
        joined = "\n".join(stmts)

        assert "CREATE TABLE IF NOT EXISTS trading_council.thread_subscriptions" in joined
        assert "PRIMARY KEY (thread_id, desk_id)" in joined
        assert "role TEXT NOT NULL CHECK (role IN ('author', 'peer', 'specialist'))" in joined

        assert "CREATE TABLE IF NOT EXISTS trading_council.thread_events" in joined
        assert "dedup_key TEXT UNIQUE" in joined
        assert "payload_json JSONB" in joined
        assert "created_at TIMESTAMPTZ NOT NULL" in joined
        assert "processed_at TIMESTAMPTZ" in joined
        assert (
            "event_type TEXT NOT NULL CHECK (event_type IN "
            "('memo_posted', 'peer_replied', 'revision_requested', 'cio_challenge', 'consensus_approved'))"
            in joined
        )
        assert (
            "status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed'))"
            in joined
        )

        assert (
            "CREATE INDEX IF NOT EXISTS idx_thread_subscriptions_thread "
            "ON trading_council.thread_subscriptions (thread_id)"
            in stmts
        )
        assert (
            "CREATE INDEX IF NOT EXISTS idx_thread_events_status_created "
            "ON trading_council.thread_events (status, created_at)"
            in stmts
        )
        assert (
            "CREATE INDEX IF NOT EXISTS idx_thread_events_thread_created "
            "ON trading_council.thread_events (thread_id, created_at)"
            in stmts
        )

        with pytest.raises(ValueError, match="conflicts with DSN"):
            CouncilStore(dsn="postgresql://localhost/neuros", backend="sqlite")

        with pytest.raises(ValueError, match="Unsupported backend"):
            CouncilStore(dsn=":memory:", backend="mysql")

    def test_postgres_claim_uses_for_update_skip_locked_and_hydrates(self) -> None:
        description = [
            ("event_id",),
            ("thread_id",),
            ("event_type",),
            ("target_desk_id",),
            ("round_num",),
            ("payload_json",),
            ("status",),
            ("dedup_key",),
            ("error_message",),
            ("created_at",),
            ("processed_at",),
        ]
        sample_row = (
            "evt-1",
            "thr-1",
            "memo_posted",
            "risk_red_team",
            1,
            {"revision_id": "rev-1"},
            "processing",
            "memo:rev-1:risk_red_team",
            None,
            "2026-12-31T03:10:00+00:00",
            None,
        )
        fake_conn = _FakePgConnection(rows=[sample_row], description=description)
        store = CouncilStore(
            dsn="postgresql://neuros:secret@localhost:5432/neuros",
            backend="postgres",
            connection_factory=lambda: fake_conn,
        )

        claimed = store.claim_next_thread_events(limit=5)
        assert len(claimed) == 1
        assert claimed[0]["event_id"] == "evt-1"
        assert claimed[0]["status"] == "processing"
        assert claimed[0]["payload"] == {"revision_id": "rev-1"}

        assert len(fake_conn.executed) == 1
        sql, params = fake_conn.executed[0]
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert "trading_council.thread_events" in sql
        assert "%s" in sql
        assert "?" not in sql
        assert params == (5,)

    def test_postgres_subscribe_and_enqueue_use_on_conflict_do_nothing(self) -> None:
        fake_conn = _FakePgConnection(rows=[], description=[("thread_id",), ("desk_id",), ("role",), ("subscribed_at",)])
        store = CouncilStore(
            dsn="postgresql://neuros:secret@localhost:5432/neuros",
            backend="postgres",
            connection_factory=lambda: fake_conn,
        )
        store.subscribe_desks_to_thread("thr-1", [("macro_catalyst", "author")])
        eid = store.enqueue_thread_event(
            thread_id="thr-1",
            event_type="revision_requested",
            target_desk_id="macro_catalyst",
            round_num=2,
            payload={"reason": "tighten stop"},
            dedup_key="revreq:thr-1:r2",
        )
        assert eid is not None

        insert_sub_sql, _ = fake_conn.executed[0]
        assert "ON CONFLICT (thread_id, desk_id) DO NOTHING" in insert_sub_sql
        assert "%s" in insert_sub_sql and "?" not in insert_sub_sql

        enqueue_sql, _ = fake_conn.executed[2]
        assert "ON CONFLICT (dedup_key) DO NOTHING" in enqueue_sql
        assert "%s" in enqueue_sql and "?" not in enqueue_sql

        # Simulate duplicate conflict (rowcount == 0) returning None
        dup_conn = _FakePgConnection(rowcount=0)
        dup_store = CouncilStore(
            dsn="postgresql://neuros:secret@localhost:5432/neuros",
            backend="postgres",
            connection_factory=lambda: dup_conn,
        )
        assert (
            dup_store.enqueue_thread_event(
                thread_id="thr-1",
                event_type="revision_requested",
                dedup_key="revreq:thr-1:r2",
            )
            is None
        )
