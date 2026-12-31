"""Unit & integration tests for Trading Council v3 Investment Committee Web API routes."""

from __future__ import annotations

import http.client
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import pytest

from src.council_store import CouncilStore
from src.web.server import (
    MAX_CHALLENGE_BODY_CHARS,
    MAX_REQUEST_BODY_BYTES,
    CouncilWebServer,
    create_server,
)


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: Any = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    body = None
    headers: dict[str, str] = {}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        base_url,
        path,
        method=method,
        body=body,
        headers=headers,
    )
    return status, resp_headers, json.loads(raw.decode("utf-8"))


@contextmanager
def _running_server(
    store: CouncilStore,
    *,
    trigger_fn: Callable[..., Any] | None = None,
    ic_trigger_fn: Callable[..., Any] | None = None,
) -> Iterator[tuple[CouncilWebServer, str]]:
    server = create_server(
        host="127.0.0.1",
        port=0,
        store=store,
        trigger_fn=trigger_fn,
        ic_trigger_fn=ic_trigger_fn,
        init_schema=True,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    try:
        yield server, base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _seed_sample_threads(store: CouncilStore) -> dict[str, str]:
    """Seed multiple threads with revisions, replies, citations, desk runs, and audits."""
    t_open = store.create_thread(
        title="NVDA AI Data Center Breakout",
        originating_desk="quant_technicals",
        memo_kind="trade_pick",
        symbol="NVDA",
        status="IN_REVISION",
        current_round=2,
        policy_audit={"allowed": True, "kill_switch_level": "normal", "violations": []},
        execution_audit={"dry_run": True, "status": "pending"},
        thread_id="thread-nvda-1",
        created_at="2026-12-30T14:00:00+00:00",
        updated_at="2026-12-30T14:20:00+00:00",
    )
    rev1 = store.save_memo_revision(
        thread_id=t_open,
        version_num=1,
        desk_id="quant_technicals",
        memo_kind="trade_pick",
        thesis="NVDA breaking out of multi-week consolidation on strong volume.",
        evidence=[{"tool": "get_equity_historicals", "summary": "20d breakout"}],
        trade_params={"side": "buy", "entry": 140.0, "stop": 132.0, "target": 160.0},
        bear_case="Semiconductor export restrictions could compress multiples.",
        revision_id="rev-nvda-v1",
        created_at="2026-12-30T14:01:00+00:00",
    )
    rev2 = store.save_memo_revision(
        thread_id=t_open,
        version_num=2,
        desk_id="quant_technicals",
        memo_kind="trade_pick",
        thesis="Tightened stop and confirmed earnings date > 3 weeks out.",
        evidence=[{"tool": "get_earnings_calendar", "summary": "Earnings 32 days out"}],
        trade_params={"side": "buy", "entry": 140.0, "stop": 134.0, "target": 160.0},
        bear_case="Gross margin normalization in H2.",
        changes_summary="Tightened stop from 132 to 134 and added earnings check.",
        revision_id="rev-nvda-v2",
        created_at="2026-12-30T14:15:00+00:00",
    )
    reply1 = store.save_thread_reply(
        thread_id=t_open,
        round_num=1,
        desk_id="risk_red_team",
        verdict="REVISE",
        revision_id=rev1,
        confidence=0.81,
        rationale="Stop is too wide; please verify earnings calendar.",
        gaps=["Check next earnings date", "Tighten stop loss"],
        reply_id="rep-nvda-1",
        created_at="2026-12-30T14:05:00+00:00",
    )
    store.save_research_citation(
        thread_id=t_open,
        revision_id=rev1,
        tool="get_equity_historicals",
        symbol="NVDA",
        captured_at="2026-12-30T14:00:30+00:00",
        key_metrics={"close": 140.2, "volume_ratio": 1.6},
        summary="20-day high breakout on 1.6x avg volume.",
        citation_id="cit-nvda-1",
    )
    store.save_research_citation(
        thread_id=t_open,
        revision_id=rev2,
        reply_id=reply1,
        tool="get_earnings_calendar",
        symbol="NVDA",
        captured_at="2026-12-30T14:14:00+00:00",
        key_metrics={"days_to_earnings": 32},
        summary="Next earnings report in 32 days.",
        citation_id="cit-nvda-2",
    )
    store.save_desk_run(
        thread_id=t_open,
        round_num=1,
        logical_desk="quant_technicals",
        physical_provider="codex",
        status="completed",
        latency_ms=1420,
        run_id="run-nvda-1",
        created_at="2026-12-30T14:01:00+00:00",
    )
    store.save_desk_run(
        thread_id=t_open,
        round_num=1,
        logical_desk="risk_red_team",
        physical_provider="claude",
        failover_from="gemini",
        failover_reason="rate_limited",
        is_same_provider_subagent=False,
        status="completed",
        latency_ms=1850,
        run_id="run-nvda-2",
        created_at="2026-12-30T14:05:00+00:00",
    )

    t_approved = store.create_thread(
        title="MSFT Cloud Margin Expansion",
        originating_desk="fundamental_balance_sheet",
        memo_kind="trade_pick",
        symbol="MSFT",
        status="CONSENSUS_APPROVED",
        current_round=2,
        policy_audit={"allowed": True, "kill_switch_level": "normal", "violations": []},
        thread_id="thread-msft-2",
        created_at="2026-12-30T13:00:00+00:00",
        updated_at="2026-12-30T14:30:00+00:00",
    )
    t_killed = store.create_thread(
        title="MEME High-Beta Speculation",
        originating_desk="macro_catalyst",
        memo_kind="trade_pick",
        symbol="MEME",
        status="KILLED",
        current_round=1,
        thread_id="thread-meme-3",
        created_at="2026-12-30T12:00:00+00:00",
        updated_at="2026-12-30T12:30:00+00:00",
    )
    return {"nvda": t_open, "msft": t_approved, "meme": t_killed}


def test_list_threads_and_status_filter(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'threads.db'}")
    with _running_server(store) as (_server, base_url):
        # Empty initially
        status, headers, body = _http_json(base_url, "/api/threads")
        assert status == 200
        assert body["threads"] == []
        assert body["count"] == 0
        assert body["limit"] == 50
        assert body["trigger"]["running"] is False
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("Cache-Control") == "no-store"

        ids = _seed_sample_threads(store)

        # List all threads (newest updated_at first)
        status, _hdrs, body = _http_json(base_url, "/api/threads")
        assert status == 200
        assert body["count"] == 3
        assert [t["thread_id"] for t in body["threads"]] == [
            ids["msft"],
            ids["nvda"],
            ids["meme"],
        ]

        # Filter by status (case-insensitive normalization supported)
        status, _hdrs, filtered = _http_json(base_url, "/api/threads?status=IN_REVISION")
        assert status == 200
        assert filtered["count"] == 1
        assert filtered["threads"][0]["thread_id"] == ids["nvda"]

        status, _hdrs, filtered_lower = _http_json(
            base_url, "/api/threads?status=consensus_approved"
        )
        assert status == 200
        assert filtered_lower["count"] == 1
        assert filtered_lower["threads"][0]["thread_id"] == ids["msft"]

        # Filter by symbol (case-insensitive normalization supported)
        status, _hdrs, by_symbol = _http_json(base_url, "/api/threads?symbol=nvda")
        assert status == 200
        assert by_symbol["count"] == 1
        assert by_symbol["threads"][0]["thread_id"] == ids["nvda"]

        # Combined status + symbol filtering (matching and non-matching)
        status, _hdrs, combined_match = _http_json(
            base_url, "/api/threads?status=in_revision&symbol=nvda"
        )
        assert status == 200
        assert combined_match["count"] == 1
        assert combined_match["threads"][0]["thread_id"] == ids["nvda"]

        status, _hdrs, combined_miss = _http_json(
            base_url, "/api/threads?status=KILLED&symbol=nvda"
        )
        assert status == 200
        assert combined_miss["count"] == 0
        assert combined_miss["threads"] == []

        # Limit parameter
        status, _hdrs, limited = _http_json(base_url, "/api/threads?limit=2")
        assert status == 200
        assert limited["count"] == 2
        assert limited["limit"] == 2

        # Invalid status -> 400
        status, _hdrs, err = _http_json(base_url, "/api/threads?status=UNKNOWN_STATUS")
        assert status == 400
        assert "error" in err

        # Invalid limit -> 400
        for bad_limit in ("0", "-1", "abc", "201"):
            status, _hdrs, err = _http_json(base_url, f"/api/threads?limit={bad_limit}")
            assert status == 400
            assert "error" in err
    store.close()


def test_thread_detail_and_404_handling(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'detail.db'}")
    with _running_server(store) as (_server, base_url):
        ids = _seed_sample_threads(store)

        status, headers, detail = _http_json(base_url, f"/api/threads/{ids['nvda']}")
        assert status == 200
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert detail["thread_id"] == ids["nvda"]
        assert detail["symbol"] == "NVDA"
        assert detail["status"] == "IN_REVISION"
        assert detail["current_round"] == 2

        # Memo revisions (v1, v2)
        assert len(detail["memo_revisions"]) == 2
        assert [r["version_num"] for r in detail["memo_revisions"]] == [1, 2]
        assert detail["memo_revisions"][1]["changes_summary"].startswith("Tightened stop")

        # Replies
        assert len(detail["replies"]) == 1
        assert detail["replies"][0]["verdict"] == "REVISE"
        assert detail["replies"][0]["desk_id"] == "risk_red_team"

        # Citations
        assert len(detail["citations"]) == 2
        assert {c["tool"] for c in detail["citations"]} == {
            "get_equity_historicals",
            "get_earnings_calendar",
        }

        # Desk runs with failover metadata
        assert len(detail["desk_runs"]) == 2
        failover_run = detail["desk_runs"][1]
        assert failover_run["logical_desk"] == "risk_red_team"
        assert failover_run["physical_provider"] == "claude"
        assert failover_run["failover_from"] == "gemini"
        assert failover_run["failover_reason"] == "rate_limited"
        assert failover_run["is_same_provider_subagent"] is False

        # Policy & execution audit
        assert detail["policy_audit"] == {
            "allowed": True,
            "kill_switch_level": "normal",
            "violations": [],
        }
        assert detail["execution_audit"] == {"dry_run": True, "status": "pending"}

        # Missing thread -> 404 JSON
        status, _hdrs, not_found = _http_json(base_url, "/api/threads/nonexistent-thread")
        assert status == 404
        assert "error" in not_found

        # Malformed/nested path -> 404 JSON
        status, _hdrs, nested = _http_json(base_url, "/api/threads/a/b")
        assert status == 404
        assert "error" in nested
    store.close()


def test_threads_trigger_async_202_and_409_isolated_from_v2() -> None:
    store = CouncilStore(dsn=":memory:")
    ic_started = threading.Event()
    ic_release = threading.Event()
    v2_calls: list[dict[str, Any]] = []
    ic_calls: list[dict[str, Any]] = []

    def fake_v2_trigger(session_id: str | None = None, dry_run: bool = True) -> str:
        v2_calls.append({"session_id": session_id, "dry_run": dry_run})
        return session_id or "v2-sess-ok"

    def fake_ic_trigger(
        store: CouncilStore,
        *,
        dry_run: bool = True,
        trigger_source: str = "web_ui",
        run_date: str | None = None,
        session_id: str | None = None,
    ) -> str:
        ic_calls.append(
            {
                "dry_run": dry_run,
                "trigger_source": trigger_source,
                "run_date": run_date,
                "session_id": session_id,
            }
        )
        ic_started.set()
        ic_release.wait(timeout=5.0)
        store.create_thread(
            title="Triggered IC Memo",
            originating_desk="macro_catalyst",
            symbol="AMD",
            status="OPEN",
            thread_id="thread-triggered-1",
        )
        return session_id or "ic-run-1"

    with _running_server(
        store,
        trigger_fn=fake_v2_trigger,
        ic_trigger_fn=fake_ic_trigger,
    ) as (server, base_url):
        # First v3 IC trigger -> 202 Accepted
        status, _hdrs, accepted = _http_json(
            base_url,
            "/api/threads/trigger",
            method="POST",
            payload={"dry_run": True, "trigger_source": "ic_board", "run_date": "2026-12-30"},
        )
        assert status == 202
        assert accepted["accepted"] is True
        assert accepted["status"] == "running"
        assert accepted["dry_run"] is True
        assert accepted["trigger_source"] == "ic_board"
        assert isinstance(accepted["session_id"], str) and accepted["session_id"]

        assert ic_started.wait(timeout=5.0)

        # Concurrent v3 IC trigger -> 409 Conflict
        status, _hdrs, conflict = _http_json(
            base_url,
            "/api/threads/trigger",
            method="POST",
            payload={},
        )
        assert status == 409
        assert conflict["status"] == "running"
        assert conflict["session_id"] == accepted["session_id"]
        assert "error" in conflict

        # GET /api/threads reports trigger running=True
        status, _hdrs, listing = _http_json(base_url, "/api/threads")
        assert status == 200
        assert listing["trigger"]["running"] is True
        assert listing["trigger"]["active_session_id"] == accepted["session_id"]

        # v2 session trigger uses its own coordinator and is NOT blocked by v3 IC trigger
        status, _hdrs, v2_accepted = _http_json(
            base_url,
            "/api/sessions/trigger",
            method="POST",
            payload={},
        )
        assert status == 202
        assert server.trigger_coordinator.wait_for_idle(timeout=5.0)
        assert len(v2_calls) == 1

        # Release IC trigger and verify created thread is readable
        ic_release.set()
        assert server.ic_trigger_coordinator.wait_for_idle(timeout=5.0)

        status, _hdrs, listing_after = _http_json(base_url, "/api/threads")
        assert status == 200
        assert listing_after["trigger"]["running"] is False
        assert listing_after["trigger"]["last_session_id"] == accepted["session_id"]
        assert listing_after["count"] == 1
        assert listing_after["threads"][0]["thread_id"] == "thread-triggered-1"
        assert len(ic_calls) == 1
        assert ic_calls[0]["run_date"] == "2026-12-30"
    store.close()


def test_thread_challenge_comment_and_veto_transitions_to_killed(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'challenge.db'}")
    with _running_server(store) as (_server, base_url):
        ids = _seed_sample_threads(store)
        tid = ids["nvda"]

        # 1. CIO comment preserves thread status and appends CIO_COMMENT reply
        status, headers, comment_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Please double-check customer concentration risk before Round 3.",
                "author": "CIO",
            },
        )
        assert status == 200
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert comment_resp["ok"] is True
        assert comment_resp["action"] == "comment"
        assert comment_resp["verdict"] == "CIO_COMMENT"
        assert comment_resp["status"] == "IN_REVISION"
        assert comment_resp["reply_id"]
        replies = comment_resp["thread"]["replies"]
        assert replies[-1]["verdict"] == "CIO_COMMENT"
        assert replies[-1]["desk_id"] == "CIO"
        assert "customer concentration" in replies[-1]["rationale"]
        assert replies[-1]["round_num"] == 2
        assert replies[-1]["revision_id"] == "rev-nvda-v2"

        # 2. CIO veto appends CIO_VETO reply, sets status -> KILLED, and records veto audit
        status, _hdrs, veto_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "veto",
                "body": "Macro event risk tomorrow morning; stand down on semiconductors.",
                "author": "Murari (CIO)",
            },
        )
        assert status == 200
        assert veto_resp["ok"] is True
        assert veto_resp["action"] == "veto"
        assert veto_resp["verdict"] == "CIO_VETO"
        assert veto_resp["status"] == "KILLED"

        # Verify persisted via GET /api/threads/<id>
        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert detail["status"] == "KILLED"
        assert detail["replies"][-1]["verdict"] == "CIO_VETO"
        assert detail["replies"][-1]["desk_id"] == "Murari (CIO)"
        assert detail["policy_audit"]["allowed"] is False
        assert detail["policy_audit"]["cio_veto"]["vetoed"] is True
        assert detail["policy_audit"]["cio_veto"]["author"] == "Murari (CIO)"
        assert "Macro event risk" in detail["policy_audit"]["cio_veto"]["reason"]
        assert detail["policy_audit"]["cio_veto"]["reply_id"] == veto_resp["reply_id"]
        # Existing policy_audit fields were preserved
        assert detail["policy_audit"]["kill_switch_level"] == "normal"

        # Verify KILLED filter now includes this thread
        status, _hdrs, killed_list = _http_json(base_url, "/api/threads?status=KILLED")
        assert status == 200
        assert tid in {t["thread_id"] for t in killed_list["threads"]}
    store.close()


def test_thread_challenge_rejects_veto_on_executed_thread_but_allows_comment(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'executed_challenge.db'}")
    with _running_server(store) as (_server, base_url):
        original_policy_audit = {
            "allowed": True,
            "kill_switch_level": "normal",
            "violations": [],
        }
        tid = store.create_thread(
            title="AAPL Earnings Drift",
            originating_desk="fundamental_balance_sheet",
            memo_kind="trade_pick",
            symbol="AAPL",
            status="EXECUTED",
            current_round=2,
            policy_audit=original_policy_audit,
            execution_audit={"dry_run": False, "status": "filled", "order_id": "ord-123"},
            thread_id="thread-aapl-exec",
        )
        rev1 = store.save_memo_revision(
            thread_id=tid,
            version_num=1,
            desk_id="fundamental_balance_sheet",
            memo_kind="trade_pick",
            thesis="Services margin expansion supports breakout.",
            evidence=[{"tool": "get_financials", "summary": "Gross margin +120bps YoY"}],
            trade_params={"side": "buy", "entry": 225.0, "stop": 215.0, "target": 245.0},
            bear_case="China iPhone unit softness.",
            revision_id="rev-aapl-v1",
        )
        store.save_thread_reply(
            thread_id=tid,
            round_num=1,
            desk_id="risk_red_team",
            verdict="APPROVE",
            revision_id=rev1,
            confidence=0.88,
            rationale="Risk/reward and liquidity checks pass.",
            reply_id="rep-aapl-1",
        )

        # Veto on already-EXECUTED thread -> 409 Conflict, no mutations
        status, headers, err = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "veto",
                "body": "Trying to veto after execution.",
                "author": "CIO",
            },
        )
        assert status == 409
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "error" in err
        assert "executed" in err["error"].lower()

        # Verify status, policy_audit, and replies are completely unchanged
        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert detail["status"] == "EXECUTED"
        assert detail["policy_audit"] == original_policy_audit
        assert len(detail["replies"]) == 1
        assert detail["replies"][0]["reply_id"] == "rep-aapl-1"

        # Comment on EXECUTED thread still succeeds as a post-trade CIO note
        # without enqueueing a cio_challenge event (terminal thread)
        status, _hdrs, comment_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Post-trade note: monitor post-close guidance.",
                "author": "CIO",
            },
        )
        assert status == 200
        assert comment_resp["ok"] is True
        assert comment_resp["action"] == "comment"
        assert comment_resp["verdict"] == "CIO_COMMENT"
        assert comment_resp["status"] == "EXECUTED"
        assert comment_resp["event_id"] is None
        assert len(comment_resp["thread"]["replies"]) == 2
        assert comment_resp["thread"]["replies"][-1]["verdict"] == "CIO_COMMENT"
        assert comment_resp["thread"]["policy_audit"] == original_policy_audit
        assert store.list_thread_events(tid) == []
    store.close()


def test_challenge_validation_and_security_limits() -> None:
    store = CouncilStore(dsn=":memory:")
    with _running_server(store) as (server, base_url):
        tid = store.create_thread(
            title="Validation Thread",
            originating_desk="quant_technicals",
            symbol="SPY",
            status="OPEN",
            thread_id="thread-val-1",
        )

        # Missing thread -> 404
        status, _hdrs, err = _http_json(
            base_url,
            "/api/threads/missing-thread/challenge",
            method="POST",
            payload={"action": "comment", "body": "Hello", "author": "CIO"},
        )
        assert status == 404
        assert "error" in err

        # Missing body (empty POST) -> 400
        status, _hdrs, raw = _http_request(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            body=b"",
            headers={"Content-Type": "application/json"},
        )
        assert status == 400
        assert "error" in json.loads(raw.decode("utf-8"))

        # Schema validation errors -> 400
        bad_payloads = [
            {"action": "approve", "body": "invalid action"},
            {"action": "", "body": "empty action"},
            {"action": 123, "body": "non-str action"},
            {"action": "comment", "body": "   "},
            {"action": "comment", "body": None},
            {"action": "comment", "body": "x" * (MAX_CHALLENGE_BODY_CHARS + 1)},
            {"action": "comment", "body": "ok", "author": "   "},
            {"action": "comment", "body": "ok", "author": 42},
            {"action": "comment", "body": "ok", "author": "A" * 200},
        ]
        for bad in bad_payloads:
            status, _hdrs, err = _http_json(
                base_url,
                f"/api/threads/{tid}/challenge",
                method="POST",
                payload=bad,
            )
            assert status == 400, f"Expected 400 for payload={bad!r}, got {status}"
            assert "error" in err

        # Oversized Content-Length (> 64 KiB) -> 413 Request Entity Too Large
        oversized = b"{" + b" " * MAX_REQUEST_BODY_BYTES + b"}"
        status, _hdrs, raw = _http_request(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            body=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert status == 413
        assert "error" in json.loads(raw.decode("utf-8"))

        # Transfer-Encoding: chunked without Content-Length -> 411 Length Required
        host, port = server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest("POST", f"/api/threads/{tid}/challenge")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            chunk = b'{"action": "comment", "body": "chunked"}'
            conn.send(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n0\r\n\r\n")
            resp = conn.getresponse()
            raw = resp.read()
            assert resp.status == 411
            assert "error" in json.loads(raw.decode("utf-8"))
        finally:
            conn.close()

        # Default author when omitted -> "CIO"
        status, _hdrs, ok_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={"action": "comment", "body": "Default author check"},
        )
        assert status == 200
        assert ok_resp["thread"]["replies"][-1]["desk_id"] == "CIO"
    store.close()


def test_threads_trigger_validation_and_error_sanitization() -> None:
    store = CouncilStore(dsn=":memory:")

    def failing_ic_trigger() -> None:
        raise RuntimeError("internal-ic-secret-token-leak")

    with _running_server(store, ic_trigger_fn=failing_ic_trigger) as (server, base_url):
        # Invalid dry_run / run_date -> 400
        status, _hdrs, err = _http_json(
            base_url,
            "/api/threads/trigger",
            method="POST",
            payload={"dry_run": "yes"},
        )
        assert status == 400
        assert "error" in err

        status, _hdrs, err = _http_json(
            base_url,
            "/api/threads/trigger",
            method="POST",
            payload={"run_date": "2026-02-30"},
        )
        assert status == 400
        assert "error" in err

        # Failing background IC trigger does not leak raw exception details
        status, _hdrs, accepted = _http_json(
            base_url,
            "/api/threads/trigger",
            method="POST",
            payload={},
        )
        assert status == 202
        assert server.ic_trigger_coordinator.wait_for_idle(timeout=5.0)
        snap = server.ic_trigger_coordinator.status_snapshot()
        assert snap["running"] is False
        assert snap["last_error"] == "IC pass execution failed"
        assert "secret" not in (snap["last_error"] or "")
    store.close()


def test_thread_challenge_enqueues_cio_challenge_event_and_veto_does_not(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'cio_events.db'}")
    with _running_server(store) as (_server, base_url):
        ids = _seed_sample_threads(store)
        tid = ids["nvda"]

        # 1. Comment on active (IN_REVISION) thread enqueues cio_challenge targeting originating_desk
        status, _hdrs, comment_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Check gross margin sensitivity to H2 datacenter mix.",
                "author": "Murari (CIO)",
            },
        )
        assert status == 200
        assert comment_resp["ok"] is True
        assert comment_resp["action"] == "comment"
        assert comment_resp["event_id"] is not None
        event_id = comment_resp["event_id"]
        reply_id = comment_resp["reply_id"]

        events = store.list_thread_events(tid)
        assert len(events) == 1
        ev = events[0]
        assert ev["event_id"] == event_id
        assert ev["event_type"] == "cio_challenge"
        assert ev["target_desk_id"] == "quant_technicals"
        assert ev["round_num"] == 2
        assert ev["status"] == "pending"
        assert ev["dedup_key"] == f"{tid}:cio_challenge:{reply_id}"
        assert ev["payload"] == {
            "reply_id": reply_id,
            "author": "Murari (CIO)",
            "body": "Check gross margin sensitivity to H2 datacenter mix.",
        }

        # Returned thread detail reflects the queued CIO challenge activity
        activity = comment_resp["thread"]["deliberation_activity"]
        assert activity == {
            "label": "CIO challenge queued...",
            "pending_count": 1,
            "pending_desks": ["quant_technicals"],
        }
        assert len(comment_resp["thread"]["events"]) == 1

        # 2. Veto kills thread without enqueueing any cio_challenge event
        status, _hdrs, veto_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "veto",
                "body": "Stand down ahead of macro print.",
                "author": "Murari (CIO)",
            },
        )
        assert status == 200
        assert veto_resp["status"] == "KILLED"
        assert veto_resp["event_id"] is None
        assert len(store.list_thread_events(tid)) == 1

        # 3. Comment on terminal KILLED thread does not enqueue cio_challenge
        status, _hdrs, post_kill_resp = _http_json(
            base_url,
            f"/api/threads/{tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Post-mortem note on killed thread.",
                "author": "CIO",
            },
        )
        assert status == 200
        assert post_kill_resp["status"] == "KILLED"
        assert post_kill_resp["event_id"] is None
        assert len(store.list_thread_events(tid)) == 1
    store.close()


def test_thread_detail_returns_subscriptions_events_and_deliberation_activity(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'sub_activity.db'}")
    with _running_server(store) as (_server, base_url):
        tid = store.create_thread(
            title="AVGO Custom Silicon Expansion",
            originating_desk="fundamental_balance_sheet",
            memo_kind="trade_pick",
            symbol="AVGO",
            status="OPEN",
            current_round=1,
            thread_id="thread-avgo-v31",
        )
        store.subscribe_desks_to_thread(
            tid,
            [
                ("fundamental_balance_sheet", "author"),
                ("risk_red_team", "peer"),
                ("quant_technicals", "peer"),
                ("options_structure", "specialist"),
            ],
            subscribed_at="2026-12-30T15:00:00+00:00",
        )

        # Initially idle with 4 subscribed desks and no events
        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert len(detail["subscriptions"]) == 4
        assert {
            (s["desk_id"], s["role"]) for s in detail["subscriptions"]
        } == {
            ("fundamental_balance_sheet", "author"),
            ("risk_red_team", "peer"),
            ("quant_technicals", "peer"),
            ("options_structure", "specialist"),
        }
        assert all(s.get("subscribed_at") for s in detail["subscriptions"])
        assert detail["events"] == []
        assert detail["deliberation_activity"] == {
            "label": "Idle",
            "pending_count": 0,
            "pending_desks": [],
        }

        # Pending memo_posted events -> "Waiting on peer desks..."
        ev_peer_1 = store.enqueue_thread_event(
            thread_id=tid,
            event_type="memo_posted",
            target_desk_id="risk_red_team",
            round_num=1,
            payload={"version_num": 1},
            dedup_key=f"{tid}:memo_posted:1:risk_red_team",
        )
        ev_peer_2 = store.enqueue_thread_event(
            thread_id=tid,
            event_type="memo_posted",
            target_desk_id="quant_technicals",
            round_num=1,
            payload={"version_num": 1},
            dedup_key=f"{tid}:memo_posted:1:quant_technicals",
        )
        assert ev_peer_1 and ev_peer_2

        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert len(detail["events"]) == 2
        assert detail["deliberation_activity"] == {
            "label": "Waiting on peer desks...",
            "pending_count": 2,
            "pending_desks": ["risk_red_team", "quant_technicals"],
        }

        # Complete peer events and enqueue revision_requested -> "Revision requested..."
        store.complete_thread_event(ev_peer_1)
        store.complete_thread_event(ev_peer_2)
        ev_rev = store.enqueue_thread_event(
            thread_id=tid,
            event_type="revision_requested",
            target_desk_id="fundamental_balance_sheet",
            round_num=1,
            payload={"gaps": ["Check debt maturity schedule"]},
            dedup_key=f"{tid}:revision_requested:1",
        )
        assert ev_rev

        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert len(detail["events"]) == 3
        assert detail["deliberation_activity"] == {
            "label": "Revision requested...",
            "pending_count": 1,
            "pending_desks": ["fundamental_balance_sheet"],
        }

        # Complete revision and enqueue consensus_approved -> "Execution queued..."
        store.complete_thread_event(ev_rev)
        ev_exec = store.enqueue_thread_event(
            thread_id=tid,
            event_type="consensus_approved",
            target_desk_id=None,
            round_num=2,
            payload={"approvals": 2, "total": 2},
            dedup_key=f"{tid}:consensus_approved:2",
        )
        assert ev_exec

        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert detail["deliberation_activity"] == {
            "label": "Execution queued...",
            "pending_count": 1,
            "pending_desks": [],
        }

        # Complete execution event -> "Idle" while preserving recent events
        store.complete_thread_event(ev_exec)
        status, _hdrs, detail = _http_json(base_url, f"/api/threads/{tid}")
        assert status == 200
        assert len(detail["events"]) == 4
        assert detail["deliberation_activity"] == {
            "label": "Idle",
            "pending_count": 0,
            "pending_desks": [],
        }
    store.close()
