"""Unit & integration tests for Trading Council v2 Discussion Board Web API & UI."""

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
from src.web.server import CouncilWebServer, _verdict_consensus_passed, create_server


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
) -> tuple[int, dict[str, Any]]:
    body = None
    headers: dict[str, str] = {}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, _headers, raw = _http_request(base_url, path, method=method, body=body, headers=headers)
    return status, json.loads(raw.decode("utf-8"))


@contextmanager
def _running_server(
    store: CouncilStore,
    *,
    trigger_fn: Callable[..., Any] | None = None,
) -> Iterator[tuple[CouncilWebServer, str]]:
    server = create_server(
        host="127.0.0.1",
        port=0,
        store=store,
        trigger_fn=trigger_fn,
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


def _seed_sample_session(store: CouncilStore, *, session_id: str = "sess-001") -> str:
    store.create_session(
        run_date="2026-12-30",
        trigger_source="scheduled",
        status="completed",
        snapshot={"account": {"equity_usd": 1000.0}},
        summary="proposals=2; consensus_passed=1; policy_allowed=1; policy_blocked=0; consensus_rejected=1",
        session_id=session_id,
        started_at="2026-12-30T14:30:00+00:00",
    )

    p1 = store.save_proposal(
        session_id=session_id,
        agent_name="gemini",
        ticker="AAPL",
        side="buy",
        sleeve="active",
        instrument="stock",
        thesis="Breakout above 20-day resistance with strong volume.",
        entry_price=180.0,
        stop_price=172.0,
        target_price=196.0,
        notional_usd=180.0,
        risk_usd=8.0,
        horizon="2-4 weeks",
        proposal_id=f"{session_id}-p1",
    )
    store.save_critique(
        session_id=session_id,
        proposal_id=p1,
        reviewer_agent="codex",
        critique_text="Clean risk/reward and well within sleeve caps.",
    )
    store.save_vote(
        session_id=session_id,
        proposal_id=p1,
        voter_agent="codex",
        verdict="APPROVE",
        confidence=0.84,
        rationale="Positive momentum and tight stop.",
    )
    store.save_critique(
        session_id=session_id,
        proposal_id=p1,
        reviewer_agent="claude",
        critique_text="Earnings are 5 weeks out; thesis is sound.",
    )
    store.save_vote(
        session_id=session_id,
        proposal_id=p1,
        voter_agent="claude",
        verdict="APPROVE",
        confidence=0.78,
        rationale="Good asymmetry.",
    )
    store.save_policy_verdict(
        session_id=session_id,
        proposal_id=p1,
        allowed=True,
        kill_switch_level="normal",
        size_multiplier=1.0,
        violations=[],
        consensus_approvals=3,
        consensus_total=3,
    )
    store.save_execution_record(
        session_id=session_id,
        proposal_id=p1,
        ticker="AAPL",
        side="buy",
        dry_run=True,
        status="reviewed",
        review_payload={"estimated_cost": 180.0, "order_type": "limit"},
        place_payload=None,
    )

    p2 = store.save_proposal(
        session_id=session_id,
        agent_name="codex",
        ticker="GOOGL",
        side="buy",
        sleeve="active",
        instrument="stock",
        thesis="Should fail consensus and policy.",
        entry_price=190.0,
        stop_price=180.0,
        target_price=210.0,
        notional_usd=190.0,
        risk_usd=10.0,
        horizon="1-2 weeks",
        proposal_id=f"{session_id}-p2",
    )
    store.save_critique(
        session_id=session_id,
        proposal_id=p2,
        reviewer_agent="claude",
        critique_text="GOOGL is restricted under COUNCIL.md.",
    )
    store.save_vote(
        session_id=session_id,
        proposal_id=p2,
        voter_agent="claude",
        verdict="REJECT",
        confidence=0.95,
        rationale="Banned ticker.",
    )
    store.save_policy_verdict(
        session_id=session_id,
        proposal_id=p2,
        allowed=False,
        kill_switch_level="normal",
        size_multiplier=1.0,
        violations=[
            {"rule": "consensus_not_reached", "message": "Consensus not reached (1/3 approvals)."}
        ],
        consensus_approvals=1,
        consensus_total=3,
    )

    store.complete_session(
        session_id=session_id,
        status="completed",
        summary="proposals=2; consensus_passed=1; policy_allowed=1; policy_blocked=0; consensus_rejected=1",
        completed_at="2026-12-30T14:31:00+00:00",
    )
    return session_id


def test_health_and_index_page(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'board.db'}")
    with _running_server(store) as (_server, base_url):
        status, health = _http_json(base_url, "/health")
        assert status == 200
        assert health == {"ok": True, "sessions_count": 0, "trigger_running": False}

        _seed_sample_session(store)
        status, health = _http_json(base_url, "/health")
        assert status == 200
        assert health["ok"] is True
        assert health["sessions_count"] == 1

        status, headers, raw_html = _http_request(base_url, "/")
        assert status == 200
        assert "text/html" in headers.get("Content-Type", "")
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert "Content-Security-Policy" in headers

        html = raw_html.decode("utf-8")
        assert "Trading Council" in html
        assert "Run Council Session" in html
        assert "/api/sessions/trigger" in html
        # Self-contained UI: zero external CDN scripts or stylesheets
        assert "https://cdn" not in html
        assert "http://cdn" not in html
    store.close()


def test_list_sessions_and_session_detail(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'sessions.db'}")
    with _running_server(store) as (_server, base_url):
        sid = _seed_sample_session(store, session_id="sess-alpha")
        store.create_session(
            run_date="2026-12-31",
            trigger_source="web_ui",
            status="running",
            session_id="sess-beta",
            started_at="2026-12-31T09:00:00+00:00",
        )

        # List sessions (default limit=20)
        status, body = _http_json(base_url, "/api/sessions?limit=20")
        assert status == 200
        assert body["limit"] == 20
        assert len(body["sessions"]) == 2
        # Ordered newest-first
        assert body["sessions"][0]["id"] == "sess-beta"
        assert body["sessions"][0]["counts"] == {
            "proposals": 0,
            "consensus_passed": 0,
            "policy_allowed": 0,
            "executions": 0,
        }
        assert body["sessions"][1]["id"] == sid
        assert body["sessions"][1]["counts"] == {
            "proposals": 2,
            "consensus_passed": 1,
            "policy_allowed": 1,
            "executions": 1,
        }

        # Limit parameter works
        status, limited = _http_json(base_url, "/api/sessions?limit=1")
        assert status == 200
        assert len(limited["sessions"]) == 1
        assert limited["sessions"][0]["id"] == "sess-beta"

        # Invalid limit returns 400
        for bad_limit in ("0", "-5", "abc", "999"):
            status, err = _http_json(base_url, f"/api/sessions?limit={bad_limit}")
            assert status == 400
            assert "error" in err

        # Full session detail (200)
        status, detail = _http_json(base_url, f"/api/sessions/{sid}")
        assert status == 200
        assert detail["id"] == sid
        assert detail["status"] == "completed"
        assert detail["counts"] == {
            "proposals": 2,
            "consensus_passed": 1,
            "policy_allowed": 1,
            "executions": 1,
        }
        assert len(detail["proposals"]) == 2

        prop1 = detail["proposals"][0]
        assert prop1["ticker"] == "AAPL"
        assert prop1["agent_name"] == "gemini"
        assert prop1["consensus_passed"] is True
        assert prop1["required_approvals"] == 2
        assert len(prop1["critiques"]) == 2
        assert len(prop1["votes"]) == 2
        assert prop1["policy_verdict"]["allowed"] is True
        assert len(prop1["execution_records"]) == 1
        assert prop1["execution_records"][0]["dry_run"] is True

        prop2 = detail["proposals"][1]
        assert prop2["ticker"] == "GOOGL"
        assert prop2["consensus_passed"] is False
        assert prop2["policy_verdict"]["allowed"] is False
        assert prop2["policy_verdict"]["violations"][0]["rule"] == "consensus_not_reached"

        # Unknown session ID -> 404
        status, not_found = _http_json(base_url, "/api/sessions/does-not-exist")
        assert status == 404
        assert "error" in not_found
    store.close()


def test_trigger_session_async_and_concurrent_conflict() -> None:
    store = CouncilStore(dsn=":memory:")
    started_event = threading.Event()
    release_event = threading.Event()
    captured_calls: list[dict[str, Any]] = []

    def fake_trigger(
        store: CouncilStore,
        *,
        dry_run: bool = True,
        trigger_source: str = "web_ui",
        session_id: str | None = None,
    ) -> str:
        captured_calls.append(
            {"dry_run": dry_run, "trigger_source": trigger_source, "session_id": session_id}
        )
        started_event.set()
        release_event.wait(timeout=5.0)
        return store.create_session(
            run_date="2026-12-30",
            trigger_source=trigger_source,
            status="completed",
            session_id=session_id,
        )

    with _running_server(store, trigger_fn=fake_trigger) as (server, base_url):
        # First trigger -> 202 Accepted (default dry_run=True)
        status, accepted = _http_json(base_url, "/api/sessions/trigger", method="POST", payload={})
        assert status == 202
        assert accepted["accepted"] is True
        assert accepted["status"] == "running"
        assert accepted["dry_run"] is True
        assert accepted["trigger_source"] == "web_ui"
        assert isinstance(accepted["session_id"], str) and accepted["session_id"]

        assert started_event.wait(timeout=5.0)

        # Overlapping concurrent trigger -> 409 Conflict
        status, conflict = _http_json(base_url, "/api/sessions/trigger", method="POST", payload={})
        assert status == 409
        assert conflict["status"] == "running"
        assert conflict["session_id"] == accepted["session_id"]
        assert "error" in conflict

        # Health reflects trigger_running=True while in progress
        status, health = _http_json(base_url, "/health")
        assert status == 200
        assert health["trigger_running"] is True

        # Release background run and wait for completion
        release_event.set()
        assert server.trigger_coordinator.wait_for_idle(timeout=5.0)

        # Session persisted by fake_trigger is now readable via API
        status, detail = _http_json(base_url, f"/api/sessions/{accepted['session_id']}")
        assert status == 200
        assert detail["id"] == accepted["session_id"]
        assert len(captured_calls) == 1
        assert captured_calls[0]["dry_run"] is True

        # Next trigger succeeds once prior run finished
        status, second = _http_json(
            base_url,
            "/api/sessions/trigger",
            method="POST",
            payload={"dry_run": False, "trigger_source": "cli_test"},
        )
        assert status == 202
        assert second["dry_run"] is False
        assert second["trigger_source"] == "cli_test"
        assert server.trigger_coordinator.wait_for_idle(timeout=5.0)
    store.close()


def test_error_handling_and_no_stack_trace_leaks() -> None:
    store = CouncilStore(dsn=":memory:")

    def failing_trigger() -> None:
        raise RuntimeError("sensitive internal secret boom")

    with _running_server(store, trigger_fn=failing_trigger) as (server, base_url):
        # Malformed JSON body -> 400
        status, _hdrs, raw = _http_request(
            base_url,
            "/api/sessions/trigger",
            method="POST",
            body=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        assert status == 400
        assert "error" in json.loads(raw.decode("utf-8"))

        # Non-boolean dry_run -> 400
        status, err = _http_json(
            base_url,
            "/api/sessions/trigger",
            method="POST",
            payload={"dry_run": "yes"},
        )
        assert status == 400
        assert "error" in err

        # Background trigger error releases lock and does not expose raw exception text
        status, accepted = _http_json(base_url, "/api/sessions/trigger", method="POST", payload={})
        assert status == 202
        assert server.trigger_coordinator.wait_for_idle(timeout=5.0)
        snap = server.trigger_coordinator.status_snapshot()
        assert snap["running"] is False
        assert snap["last_error"] == "Council session execution failed"
        assert "secret" not in (snap["last_error"] or "")

        # Unknown routes -> 404 JSON
        status, err = _http_json(base_url, "/api/unknown")
        assert status == 404
        assert "error" in err

        # Unsupported method -> 405 JSON
        status, _hdrs, raw = _http_request(base_url, "/api/sessions", method="DELETE")
        assert status == 405
        assert "error" in json.loads(raw.decode("utf-8"))

        # Simulated internal store error -> 500 JSON with no traceback leak
        def broken_list_sessions(limit: int = 20) -> list[dict[str, Any]]:
            raise RuntimeError("db password leaked here")

        server.store.list_sessions = broken_list_sessions  # type: ignore[method-assign]
        status, err = _http_json(base_url, "/api/sessions")
        assert status == 500
        assert err == {"error": "Internal server error"}
    store.close()


def test_head_requests_and_tightened_csp(tmp_path) -> None:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'head.db'}")
    with _running_server(store) as (_server, base_url):
        # HEAD /health -> 200 with headers and empty body
        status, headers, raw = _http_request(base_url, "/health", method="HEAD")
        assert status == 200
        assert raw == b""
        assert "application/json" in headers.get("Content-Type", "")
        assert int(headers.get("Content-Length", "0")) > 0
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"

        # HEAD / -> 200 with HTML headers, tightened CSP, and empty body
        status, headers, raw = _http_request(base_url, "/", method="HEAD")
        assert status == 200
        assert raw == b""
        assert "text/html" in headers.get("Content-Type", "")
        assert int(headers.get("Content-Length", "0")) > 0
        csp = headers.get("Content-Security-Policy", "")
        assert "frame-ancestors 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "form-action 'self'" in csp

        # HEAD on unknown path -> 404 with empty body
        status, _headers, raw = _http_request(base_url, "/api/does-not-exist", method="HEAD")
        assert status == 404
        assert raw == b""

        # GET / includes tightened CSP and chained setTimeout polling (no setInterval)
        status, headers, raw_html = _http_request(base_url, "/", method="GET")
        assert status == 200
        csp = headers.get("Content-Security-Policy", "")
        assert "frame-ancestors 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "form-action 'self'" in csp
        html = raw_html.decode("utf-8")
        assert "setInterval(" not in html
        assert "setTimeout(" in html
        assert "last_error" in html
        assert "last_session_id" in html
    store.close()


def test_trigger_strict_run_date_and_chunked_rejection() -> None:
    store = CouncilStore(dsn=":memory:")
    captured_dates: list[str | None] = []

    def capture_trigger(run_date: str | None = None, session_id: str | None = None) -> str:
        captured_dates.append(run_date)
        return session_id or "sess-date-ok"

    with _running_server(store, trigger_fn=capture_trigger) as (server, base_url):
        # Malformed run_date values -> 400 Bad Request
        for bad_date in (
            "",
            "   ",
            "2026-1-1",
            "20260101",
            "2026-13-01",
            "2026-02-30",
            "2026-W01-1",
            "not-a-date",
            12345,
        ):
            status, err = _http_json(
                base_url,
                "/api/sessions/trigger",
                method="POST",
                payload={"run_date": bad_date},
            )
            assert status == 400, f"Expected 400 for run_date={bad_date!r}, got {status}"
            assert "error" in err

        # Valid strict ISO run_date -> 202 Accepted
        status, accepted = _http_json(
            base_url,
            "/api/sessions/trigger",
            method="POST",
            payload={"run_date": "2026-12-30"},
        )
        assert status == 202
        assert accepted["accepted"] is True
        assert server.trigger_coordinator.wait_for_idle(timeout=5.0)
        assert captured_dates == ["2026-12-30"]

        # Transfer-Encoding: chunked without Content-Length -> 411 Length Required
        host, port = server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest("POST", "/api/sessions/trigger")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            chunk = b'{"dry_run": true}'
            conn.send(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n0\r\n\r\n")
            resp = conn.getresponse()
            raw = resp.read()
            assert resp.status == 411
            payload = json.loads(raw.decode("utf-8"))
            assert "error" in payload
        finally:
            conn.close()
    store.close()


def test_verdict_consensus_passed_rejects_bools() -> None:
    # bool is a subclass of int in Python; must not be treated as valid approval counts
    assert _verdict_consensus_passed(
        {"consensus_approvals": True, "consensus_total": True, "allowed": False}
    ) == (False, None)
    assert _verdict_consensus_passed(
        {"consensus_approvals": True, "consensus_total": 3, "allowed": False}
    ) == (False, None)
    assert _verdict_consensus_passed(
        {"consensus_approvals": 2, "consensus_total": True, "allowed": False}
    ) == (False, None)
    assert _verdict_consensus_passed(
        {"consensus_approvals": False, "consensus_total": False, "allowed": False}
    ) == (False, None)

    # Canonical integer counts use required_consensus_approvals (>= 2/3)
    assert _verdict_consensus_passed(
        {"consensus_approvals": 2, "consensus_total": 3, "allowed": True}
    ) == (True, 2)
    assert _verdict_consensus_passed(
        {"consensus_approvals": 1, "consensus_total": 3, "allowed": False}
    ) == (False, 2)


def test_v3_ic_board_ui_csp_zero_cdn_and_hooks(tmp_path) -> None:
    """Verify upgraded index.html serves v3 IC Board UI with tightened CSP and safe DOM rendering."""
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'v3_ui.db'}")
    with _running_server(store) as (_server, base_url):
        status, headers, raw_html = _http_request(base_url, "/", method="GET")
        assert status == 200
        assert "text/html" in headers.get("Content-Type", "")
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("Referrer-Policy") == "no-referrer"

        csp = headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "form-action 'self'" in csp
        assert "connect-src 'self'" in csp

        html = raw_html.decode("utf-8")

        # Zero external CDN links or external script/stylesheet URLs
        assert "https://" not in html
        assert "http://" not in html

        # Safe DOM rendering & chained polling (no unsafe HTML injection or setInterval)
        assert ".innerHTML" not in html
        assert ".outerHTML" not in html
        assert "insertAdjacentHTML" not in html
        assert "setInterval(" not in html
        assert "setTimeout(" in html

        # Tab toggle preserving legacy v2 sessions alongside v3 IC Research Threads
        assert "IC Research Threads" in html
        assert "Legacy Sessions" in html

        # v3 Thread Feed filter pills & Trigger IC Run button
        for status_pill in ("ALL", "OPEN", "IN_REVISION", "CONSENSUS_APPROVED", "EXECUTED", "KILLED"):
            assert f'"{status_pill}"' in html
        assert "Trigger IC Run" in html

        # v3 IC Threads API hooks
        assert "/api/threads" in html
        assert "/api/threads/trigger" in html
        assert "/challenge" in html

        # Thread detail timeline, failover/provider badges, governance cards & CIO Action Bar
        assert "changes_summary" in html
        assert "failover_from" in html
        assert "physical_provider" in html
        assert "Final IC Vote Summary" in html
        assert "PolicyEngine Audit" in html
        assert "Execution Receipt" in html
        assert "Veto & Kill Thread" in html
        assert "Post CIO Comment" in html

        # Hardening (NEU-210): apiFetch network error handling
        assert "Network error — server unreachable" in html
        assert "status: 0" in html

        # Hardening (NEU-210): LIVE FILL badge gated on confirmed live fill without rejection
        assert "isConfirmedLiveFill" in html
        assert "LIVE (NOT FILLED)" in html
        assert "LIVE ATTEMPT" in html

        # Hardening (NEU-210): async out-of-order response guards
        assert "if (state.selectedThreadId !== threadId) return;" in html
        assert "if (state.selectedSessionId !== sessionId) return;" in html
        assert "threadsRequestSeq" in html

        # v3.1 (NEU-226): Subscribed Desks chips & Live Deliberation Activity banner
        assert "Subscribed Desks" in html
        assert "Live Deliberation Activity" in html
        assert "renderSubscribedDesksCard" in html
        assert "renderDeliberationActivityBanner" in html
        assert "deliberation_activity" in html
        assert "pending_desks" in html
        assert "sub-chip" in html
        assert "event-status-row" in html
        for role_name in ('"author"', '"peer"', '"specialist"'):
            assert role_name in html
    store.close()
