"""Discussion Board & Investment Committee HTTP JSON API and static UI server.

Uses Python stdlib ``http.server.ThreadingHTTPServer`` with zero external
dependencies and zero ``neuros`` imports.

Endpoints
---------
v2 Discussion Board (preserved):
- ``GET /`` / ``HEAD /`` -> Serves ``src/web/static/index.html``
- ``GET /health`` / ``HEAD /health`` -> ``{"ok": true, "sessions_count": <int>, "trigger_running": <bool>}``
- ``GET /api/sessions?limit=20`` -> Recent council sessions with summary counts
- ``GET /api/sessions/<session_id>`` -> Full 3-round session detail
- ``POST /api/sessions/trigger`` -> Async on-demand v2 session trigger (202 / 409)

v3 Investment Committee Threads:
- ``GET /api/threads?status=...&limit=50`` -> Persistent IC research threads
- ``GET /api/threads/<thread_id>`` -> Full thread detail (memo_revisions, replies, citations, desk_runs, audits)
- ``POST /api/threads/trigger`` -> Async on-demand v3 IC pass trigger (202 / 409)
- ``POST /api/threads/<thread_id>/challenge`` -> Record CIO comment or veto (veto -> KILLED)
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, unquote, urlparse

from src.council_store import THREAD_STATUSES, CouncilStore
from src.deliberation.engine import required_consensus_approvals

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 33107
DEFAULT_SESSIONS_LIMIT = 20
MAX_SESSIONS_LIMIT = 200
DEFAULT_THREADS_LIMIT = 50
MAX_THREADS_LIMIT = 200
MAX_REQUEST_BODY_BYTES = 64 * 1024  # 64 KiB
MAX_CHALLENGE_BODY_CHARS = 16_000
MAX_CHALLENGE_AUTHOR_CHARS = 128
VALID_CHALLENGE_ACTIONS = frozenset({"comment", "veto"})
TERMINAL_THREAD_STATUSES = frozenset({"KILLED", "EXECUTED"})
_ACTIVE_EVENT_STATUSES = frozenset({"pending", "processing"})
_MAX_DETAIL_EVENTS = 50
STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML_PATH = STATIC_DIR / "index.html"
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CSP_HEADER = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _verdict_consensus_passed(verdict: Mapping[str, Any] | None) -> tuple[bool, int | None]:
    """Determine whether a persisted policy_verdict passed >= 2/3 consensus."""
    if not verdict:
        return False, None

    approvals = verdict.get("consensus_approvals")
    total = verdict.get("consensus_total")
    if (
        isinstance(approvals, int)
        and not isinstance(approvals, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total > 0
    ):
        req = required_consensus_approvals(total)
        return approvals >= req, req

    violations = verdict.get("violations")
    if isinstance(violations, list):
        for item in violations:
            if isinstance(item, Mapping) and item.get("rule") == "consensus_not_reached":
                return False, None
    return bool(verdict.get("allowed")), None


def _summarize_session_detail(detail: Mapping[str, Any]) -> dict[str, int]:
    """Compute proposal, consensus, policy, and execution counts for a session."""
    proposals = detail.get("proposals") or []
    consensus_passed = 0
    policy_allowed = 0
    executions = 0

    for prop in proposals:
        verdict = prop.get("policy_verdict")
        passed, _ = _verdict_consensus_passed(verdict)
        if passed:
            consensus_passed += 1
        if isinstance(verdict, Mapping) and verdict.get("allowed"):
            policy_allowed += 1
        exec_records = prop.get("execution_records") or []
        executions += len(exec_records)

    return {
        "proposals": len(proposals),
        "consensus_passed": consensus_passed,
        "policy_allowed": policy_allowed,
        "executions": executions,
    }


def _enrich_session_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Add derived consensus flags and summary counts to a session detail payload."""
    enriched = dict(detail)
    enriched_proposals: list[dict[str, Any]] = []

    for prop in detail.get("proposals") or []:
        prop_copy = dict(prop)
        verdict = prop_copy.get("policy_verdict")
        passed, req = _verdict_consensus_passed(verdict)
        prop_copy["consensus_passed"] = passed
        prop_copy["required_approvals"] = req
        enriched_proposals.append(prop_copy)

    enriched["proposals"] = enriched_proposals
    enriched["counts"] = _summarize_session_detail(enriched)
    return enriched


def _default_trigger_session(
    store: CouncilStore,
    *,
    dry_run: bool = True,
    trigger_source: str = "web_ui",
    run_date: str | None = None,
    session_id: str | None = None,
) -> str:
    """Default on-demand deliberation runner when no custom trigger_fn is injected.

    Always defaults to ``dry_run=True`` and runs the 3-round DeliberationEngine
    against the configured ``CouncilStore`` using a read-only live Robinhood MCP
    portfolio snapshot (falling back to ``data.json`` if offline).
    """
    from src.connectors.portfolio_sync import (
        build_account_state_from_snapshot,
        load_portfolio_snapshot,
    )
    from src.deliberation.engine import DeliberationEngine
    from src.deliberation.providers import CLIProviderRunner
    from src.policy import AccountState

    _ = dry_run  # DeliberationEngine only deliberates & gates; never places live orders.
    _ = session_id  # DeliberationEngine allocates its own persisted session_id.
    effective_date = run_date or datetime.now(timezone.utc).date().isoformat()
    try:
        snapshot = load_portfolio_snapshot(live_sync=True, fallback_on_error=True)
        snapshot["run_date"] = effective_date
        snapshot["trigger_source"] = trigger_source
        snapshot["dry_run"] = bool(dry_run)
        account_state = build_account_state_from_snapshot(snapshot)
    except Exception as exc:
        logger.warning("Portfolio sync unavailable for trigger (%s); using fallback stub", exc)
        snapshot = {
            "run_date": effective_date,
            "trigger_source": trigger_source,
            "dry_run": bool(dry_run),
            "account": {"equity_usd": 1000.0},
            "positions": [],
        }
        account_state = AccountState(equity_usd=1000.0)
    engine = DeliberationEngine(
        providers=CLIProviderRunner(extra_args={"codex": ["--skip-git-repo-check"]}),
        store=store,
    )
    result = engine.run_session(
        snapshot=snapshot,
        account_state=account_state,
        run_date=effective_date,
        trigger_source=trigger_source,
    )
    return result.session_id


def _invoke_trigger_fn(
    trigger_fn: Callable[..., Any],
    *,
    store: CouncilStore,
    dry_run: bool,
    trigger_source: str,
    run_date: str | None,
    session_id: str,
) -> Any:
    """Invoke ``trigger_fn`` passing only the keyword arguments it accepts."""
    available: dict[str, Any] = {
        "store": store,
        "dry_run": dry_run,
        "trigger_source": trigger_source,
        "run_date": run_date,
        "session_id": session_id,
    }
    try:
        sig = inspect.signature(trigger_fn)
    except (TypeError, ValueError):
        return trigger_fn(
            store=store,
            dry_run=dry_run,
            trigger_source=trigger_source,
            run_date=run_date,
            session_id=session_id,
        )

    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw:
        return trigger_fn(**available)

    kwargs = {name: val for name, val in available.items() if name in params}
    return trigger_fn(**kwargs)


def _derive_deliberation_activity(events: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Derive a concise live deliberation activity summary from thread events."""
    active_events = [
        ev
        for ev in events
        if isinstance(ev, Mapping)
        and str(ev.get("status") or "").strip().lower() in _ACTIVE_EVENT_STATUSES
    ]
    pending_count = len(active_events)
    if pending_count == 0:
        return {
            "label": "Idle",
            "pending_count": 0,
            "pending_desks": [],
        }

    pending_desks: list[str] = []
    seen_desks: set[str] = set()
    active_types: set[str] = set()
    for ev in active_events:
        etype = str(ev.get("event_type") or "").strip().lower()
        if etype:
            active_types.add(etype)
        desk = ev.get("target_desk_id")
        if isinstance(desk, str):
            cleaned_desk = desk.strip()
            if cleaned_desk and cleaned_desk not in seen_desks:
                seen_desks.add(cleaned_desk)
                pending_desks.append(cleaned_desk)

    if "cio_challenge" in active_types:
        label = "CIO challenge queued..."
    elif "consensus_approved" in active_types:
        label = "Execution queued..."
    elif "revision_requested" in active_types:
        label = "Revision requested..."
    elif "memo_posted" in active_types:
        label = "Waiting on peer desks..."
    elif "peer_replied" in active_types:
        label = "Evaluating peer replies..."
    else:
        label = "Deliberation active..."

    return {
        "label": label,
        "pending_count": pending_count,
        "pending_desks": pending_desks,
    }


def _select_detail_events(raw_events: list[Any]) -> list[Any]:
    """Return all active (pending/processing) events plus recent event history."""
    if len(raw_events) <= _MAX_DETAIL_EVENTS:
        return raw_events
    recent_tail = raw_events[-_MAX_DETAIL_EVENTS:]
    tail_ids = {
        ev.get("event_id")
        for ev in recent_tail
        if isinstance(ev, Mapping) and ev.get("event_id") is not None
    }
    missing_active = [
        ev
        for ev in raw_events[:-_MAX_DETAIL_EVENTS]
        if isinstance(ev, Mapping)
        and str(ev.get("status") or "").strip().lower() in _ACTIVE_EVENT_STATUSES
        and ev.get("event_id") not in tail_ids
    ]
    return missing_active + recent_tail


def _format_thread_detail(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a v3/v3.1 research thread detail payload for the HTTP API.

    Exposes ``memo_revisions`` alongside ``revisions`` (and guarantees list
    fields for ``replies``, ``citations``, ``desk_runs``, ``subscriptions``,
    and ``events``), derives ``deliberation_activity``, and preserves
    ``policy_audit`` and ``execution_audit``.
    """
    formatted = dict(detail)
    revisions = list(formatted.get("revisions") or formatted.get("memo_revisions") or [])
    formatted["memo_revisions"] = revisions
    formatted["revisions"] = revisions
    formatted["replies"] = list(formatted.get("replies") or [])
    formatted["citations"] = list(formatted.get("citations") or [])
    formatted["desk_runs"] = list(formatted.get("desk_runs") or [])
    formatted["subscriptions"] = list(formatted.get("subscriptions") or [])
    events = _select_detail_events(list(formatted.get("events") or []))
    formatted["events"] = events
    formatted["deliberation_activity"] = _derive_deliberation_activity(events)
    formatted.setdefault("policy_audit", None)
    formatted.setdefault("execution_audit", None)
    return formatted


def _default_trigger_ic_pass(
    store: CouncilStore,
    *,
    dry_run: bool = True,
    trigger_source: str = "web_ui",
    run_date: str | None = None,
    session_id: str | None = None,
) -> str:
    """Default on-demand v3 IC pass runner when no custom ic_trigger_fn is injected.

    Lazily imports the v3 IC deliberation engine if installed; otherwise raises
    a clean RuntimeError handled by ``_TriggerCoordinator``.
    """
    try:
        from src.deliberation import ic_engine  # type: ignore[attr-defined]
    except ImportError as exc:
        raise RuntimeError("v3 IC deliberation engine is not available") from exc

    runner = getattr(ic_engine, "run_ic_pass", None)
    if callable(runner):
        result = _invoke_trigger_fn(
            runner,
            store=store,
            dry_run=dry_run,
            trigger_source=trigger_source,
            run_date=run_date,
            session_id=session_id or str(uuid.uuid4()),
        )
        if isinstance(result, str) and result.strip():
            return result.strip()
        if isinstance(result, Mapping) and isinstance(result.get("session_id"), str):
            return result["session_id"]
        if hasattr(result, "session_id") and isinstance(getattr(result, "session_id"), str):
            return getattr(result, "session_id")
        return session_id or str(uuid.uuid4())

    raise RuntimeError("v3 IC deliberation engine does not expose run_ic_pass")


class _TriggerCoordinator:
    """Thread-safe coordinator preventing overlapping on-demand council runs."""

    def __init__(
        self,
        store: CouncilStore,
        trigger_fn: Callable[..., Any] | None = None,
        *,
        conflict_message: str = "A council session is already running",
        error_message: str = "Council session execution failed",
        thread_name_prefix: str = "council-trigger",
    ) -> None:
        self._store = store
        self._trigger_fn = trigger_fn or _default_trigger_session
        self._conflict_message = conflict_message
        self._error_message = error_message
        self._thread_name_prefix = thread_name_prefix
        self._lock = threading.Lock()
        self._running = False
        self._active_session_id: str | None = None
        self._last_session_id: str | None = None
        self._last_error: str | None = None
        self._active_thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "active_session_id": self._active_session_id,
                "last_session_id": self._last_session_id,
                "last_error": self._last_error,
            }

    def start_async(
        self,
        *,
        dry_run: bool = True,
        trigger_source: str = "web_ui",
        run_date: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Attempt to start an async council session.

        Returns ``(accepted, payload)``. When a session is already running,
        returns ``(False, conflict_payload)``.
        """
        with self._lock:
            if self._running:
                return False, {
                    "error": self._conflict_message,
                    "status": "running",
                    "session_id": self._active_session_id,
                }

            session_id = str(uuid.uuid4())
            self._running = True
            self._active_session_id = session_id
            self._last_error = None

            def _runner() -> None:
                resolved_sid = session_id
                error_msg: str | None = None
                try:
                    outcome = _invoke_trigger_fn(
                        self._trigger_fn,
                        store=self._store,
                        dry_run=dry_run,
                        trigger_source=trigger_source,
                        run_date=run_date,
                        session_id=session_id,
                    )
                    if isinstance(outcome, str) and outcome.strip():
                        resolved_sid = outcome.strip()
                    elif isinstance(outcome, Mapping) and isinstance(
                        outcome.get("session_id"), str
                    ):
                        resolved_sid = outcome["session_id"]
                    elif hasattr(outcome, "session_id") and isinstance(
                        getattr(outcome, "session_id"), str
                    ):
                        resolved_sid = getattr(outcome, "session_id")
                except Exception:
                    logger.exception("Background trigger failed (session_id=%s)", session_id)
                    error_msg = self._error_message
                finally:
                    with self._lock:
                        self._running = False
                        self._last_session_id = resolved_sid
                        self._active_session_id = None
                        self._last_error = error_msg

            thread = threading.Thread(
                target=_runner,
                name=f"{self._thread_name_prefix}-{session_id[:8]}",
                daemon=True,
            )
            self._active_thread = thread
            thread.start()

            return True, {
                "accepted": True,
                "status": "running",
                "session_id": session_id,
                "dry_run": dry_run,
                "trigger_source": trigger_source,
            }

    def wait_for_idle(self, timeout: float | None = 5.0) -> bool:
        """Wait for any active background trigger thread to finish (for tests/shutdown)."""
        with self._lock:
            thread = self._active_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        return not self.is_running


class CouncilWebServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding shared CouncilStore and trigger coordinators."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: CouncilStore,
        *,
        trigger_fn: Callable[..., Any] | None = None,
        ic_trigger_fn: Callable[..., Any] | None = None,
        static_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.trigger_coordinator = _TriggerCoordinator(store=store, trigger_fn=trigger_fn)
        self.ic_trigger_coordinator = _TriggerCoordinator(
            store=store,
            trigger_fn=ic_trigger_fn or _default_trigger_ic_pass,
            conflict_message="An IC pass is already running",
            error_message="IC pass execution failed",
            thread_name_prefix="ic-trigger",
        )
        self.static_dir = static_dir or STATIC_DIR
        super().__init__(server_address, CouncilRequestHandler)


class CouncilRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the Trading Council Discussion Board."""

    server: CouncilWebServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if is_html:
            self.send_header("Content-Security-Policy", _CSP_HEADER)

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        head_only: bool = False,
    ) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self._send_security_headers(is_html=False)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_error_json(
        self,
        status: int,
        message: str,
        *,
        head_only: bool = False,
    ) -> None:
        self._send_json(status, {"error": message}, head_only=head_only)

    def _send_html(
        self,
        status: int,
        html_bytes: bytes,
        *,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self._send_security_headers(is_html=True)
        self.end_headers()
        if not head_only:
            self.wfile.write(html_bytes)

    def _count_sessions(self) -> int:
        if hasattr(self.server.store, "count_sessions"):
            return int(self.server.store.count_sessions())
        # Use public CouncilStore API with a generous bound.
        return len(self.server.store.list_sessions(limit=100_000))

    # ------------------------------------------------------------------
    # HTTP method dispatch
    # ------------------------------------------------------------------

    def do_HEAD(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._handle_index(head_only=True)
                return

            if path == "/health":
                self._handle_health(head_only=True)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found", head_only=True)
        except Exception:
            logger.exception("Unhandled error during HEAD %s", self.path)
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Internal server error",
                head_only=True,
            )

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._handle_index()
                return

            if path == "/health":
                self._handle_health()
                return

            if path == "/api/sessions":
                self._handle_list_sessions(parsed.query)
                return

            if path.startswith("/api/sessions/"):
                raw_id = path[len("/api/sessions/") :]
                if "/" in raw_id or not raw_id:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
                    return
                session_id = unquote(raw_id).strip()
                if not session_id or "/" in session_id or "\x00" in session_id:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid session_id")
                    return
                self._handle_session_detail(session_id)
                return

            if path == "/api/threads":
                self._handle_list_threads(parsed.query)
                return

            if path.startswith("/api/threads/"):
                raw_id = path[len("/api/threads/") :]
                if "/" in raw_id or not raw_id:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
                    return
                thread_id = unquote(raw_id).strip()
                if not thread_id or "/" in thread_id or "\x00" in thread_id:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid thread_id")
                    return
                self._handle_thread_detail(thread_id)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
        except Exception:
            logger.exception("Unhandled error during GET %s", self.path)
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error")

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/sessions/trigger":
                self._handle_trigger_session()
                return

            if path == "/api/threads/trigger":
                self._handle_trigger_threads()
                return

            if path.startswith("/api/threads/") and path.endswith("/challenge"):
                raw_id = path[len("/api/threads/") : -len("/challenge")]
                if "/" in raw_id or not raw_id:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
                    return
                thread_id = unquote(raw_id).strip()
                if not thread_id or "/" in thread_id or "\x00" in thread_id:
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid thread_id")
                    return
                self._handle_thread_challenge(thread_id)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
        except Exception:
            logger.exception("Unhandled error during POST %s", self.path)
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error")

    def do_PUT(self) -> None:  # noqa: N802
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")

    def do_PATCH(self) -> None:  # noqa: N802
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")

    # ------------------------------------------------------------------
    # Route handlers
    # ------------------------------------------------------------------

    def _handle_index(self, *, head_only: bool = False) -> None:
        index_path = self.server.static_dir / "index.html"
        if not index_path.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "UI asset not found", head_only=head_only)
            return
        self._send_html(HTTPStatus.OK, index_path.read_bytes(), head_only=head_only)

    def _handle_health(self, *, head_only: bool = False) -> None:
        count = self._count_sessions()
        trigger_status = self.server.trigger_coordinator.status_snapshot()
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "sessions_count": count,
                "trigger_running": trigger_status["running"],
            },
            head_only=head_only,
        )

    def _handle_list_sessions(self, query_string: str) -> None:
        qs = parse_qs(query_string, keep_blank_values=False)
        limit = DEFAULT_SESSIONS_LIMIT
        if "limit" in qs and qs["limit"]:
            raw_limit = qs["limit"][0].strip()
            try:
                limit = int(raw_limit)
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "Query parameter 'limit' must be an integer",
                )
                return
            if limit < 1 or limit > MAX_SESSIONS_LIMIT:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Query parameter 'limit' must be between 1 and {MAX_SESSIONS_LIMIT}",
                )
                return

        sessions = self.server.store.list_sessions(limit=limit)
        items: list[dict[str, Any]] = []
        for sess in sessions:
            detail = self.server.store.get_session_detail(sess["id"])
            counts = (
                _summarize_session_detail(detail)
                if detail is not None
                else {
                    "proposals": 0,
                    "consensus_passed": 0,
                    "policy_allowed": 0,
                    "executions": 0,
                }
            )
            items.append(
                {
                    "id": sess["id"],
                    "run_date": sess["run_date"],
                    "status": sess["status"],
                    "trigger_source": sess["trigger_source"],
                    "summary": sess["summary"],
                    "started_at": sess["started_at"],
                    "completed_at": sess["completed_at"],
                    "counts": counts,
                }
            )

        trigger_status = self.server.trigger_coordinator.status_snapshot()
        self._send_json(
            HTTPStatus.OK,
            {
                "sessions": items,
                "limit": limit,
                "trigger": trigger_status,
            },
        )

    def _handle_session_detail(self, session_id: str) -> None:
        detail = self.server.store.get_session_detail(session_id)
        if detail is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Session not found")
            return
        self._send_json(HTTPStatus.OK, _enrich_session_detail(detail))

    def _read_json_body(self, *, required: bool = False) -> dict[str, Any] | None:
        """Read and validate a bounded JSON object request body.

        Sends the appropriate HTTP error response and returns ``None`` if
        validation fails.
        """
        raw_len = self.headers.get("Content-Length")
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if raw_len is None and transfer_encoding is not None and transfer_encoding.strip():
            self.close_connection = True
            self._send_error_json(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required; Transfer-Encoding is not supported",
            )
            return None

        if raw_len is None:
            if required:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Request body is required")
                return None
            return {}

        try:
            content_length = int(raw_len)
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
            return None
        if content_length < 0:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
            return None
        if content_length > MAX_REQUEST_BODY_BYTES:
            self.close_connection = True
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "Request body too large",
            )
            return None
        if content_length == 0:
            if required:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Request body is required")
                return None
            return {}

        raw_bytes = self.rfile.read(content_length)
        try:
            parsed_body = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid JSON request body")
            return None
        if not isinstance(parsed_body, dict):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "Request body must be a JSON object",
            )
            return None
        return parsed_body

    def _parse_trigger_params(
        self,
        body_data: Mapping[str, Any],
    ) -> tuple[bool, str, str | None] | None:
        """Validate common async trigger body parameters (dry_run, trigger_source, run_date)."""
        dry_run = body_data.get("dry_run", True)
        if not isinstance(dry_run, bool):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "'dry_run' must be a boolean")
            return None

        trigger_source = body_data.get("trigger_source", "web_ui")
        if not isinstance(trigger_source, str) or not trigger_source.strip():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'trigger_source' must be a non-empty string",
            )
            return None
        trigger_source = trigger_source.strip()

        run_date = body_data.get("run_date")
        cleaned_run_date: str | None = None
        if run_date is not None:
            if not isinstance(run_date, str) or not run_date.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be an ISO-8601 YYYY-MM-DD string",
                )
                return None
            cleaned_run_date = run_date.strip()
            if len(cleaned_run_date) != 10 or not _ISO_DATE_RE.fullmatch(cleaned_run_date):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be an ISO-8601 YYYY-MM-DD string",
                )
                return None
            try:
                date.fromisoformat(cleaned_run_date)
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be a valid ISO-8601 YYYY-MM-DD date",
                )
                return None

        return dry_run, trigger_source, cleaned_run_date

    def _handle_trigger_session(self) -> None:
        body_data = self._read_json_body(required=False)
        if body_data is None:
            return
        params = self._parse_trigger_params(body_data)
        if params is None:
            return
        dry_run, trigger_source, cleaned_run_date = params

        accepted, payload = self.server.trigger_coordinator.start_async(
            dry_run=dry_run,
            trigger_source=trigger_source,
            run_date=cleaned_run_date,
        )
        status = HTTPStatus.ACCEPTED if accepted else HTTPStatus.CONFLICT
        self._send_json(status, payload)

    # ------------------------------------------------------------------
    # v3 Investment Committee Thread route handlers
    # ------------------------------------------------------------------

    def _handle_list_threads(self, query_string: str) -> None:
        qs = parse_qs(query_string, keep_blank_values=False)
        limit = DEFAULT_THREADS_LIMIT
        if "limit" in qs and qs["limit"]:
            raw_limit = qs["limit"][0].strip()
            try:
                limit = int(raw_limit)
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "Query parameter 'limit' must be an integer",
                )
                return
            if limit < 1 or limit > MAX_THREADS_LIMIT:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Query parameter 'limit' must be between 1 and {MAX_THREADS_LIMIT}",
                )
                return

        status_filter: str | None = None
        if "status" in qs and qs["status"]:
            raw_status = qs["status"][0].strip().upper()
            if raw_status not in THREAD_STATUSES:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Query parameter 'status' must be one of {sorted(THREAD_STATUSES)}",
                )
                return
            status_filter = raw_status

        symbol_filter: str | None = None
        if "symbol" in qs and qs["symbol"]:
            cleaned_symbol = qs["symbol"][0].strip().upper()
            if cleaned_symbol:
                symbol_filter = cleaned_symbol

        threads = self.server.store.list_threads(
            status=status_filter,
            limit=limit,
            symbol=symbol_filter,
        )
        trigger_status = self.server.ic_trigger_coordinator.status_snapshot()
        self._send_json(
            HTTPStatus.OK,
            {
                "threads": threads,
                "count": len(threads),
                "limit": limit,
                "trigger": trigger_status,
            },
        )

    def _handle_thread_detail(self, thread_id: str) -> None:
        detail = self.server.store.get_thread_detail(thread_id)
        if detail is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Thread not found")
            return
        self._send_json(HTTPStatus.OK, _format_thread_detail(detail))

    def _handle_trigger_threads(self) -> None:
        body_data = self._read_json_body(required=False)
        if body_data is None:
            return
        params = self._parse_trigger_params(body_data)
        if params is None:
            return
        dry_run, trigger_source, cleaned_run_date = params

        accepted, payload = self.server.ic_trigger_coordinator.start_async(
            dry_run=dry_run,
            trigger_source=trigger_source,
            run_date=cleaned_run_date,
        )
        status = HTTPStatus.ACCEPTED if accepted else HTTPStatus.CONFLICT
        self._send_json(status, payload)

    def _handle_thread_challenge(self, thread_id: str) -> None:
        body_data = self._read_json_body(required=True)
        if body_data is None:
            return

        raw_action = body_data.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'action' must be 'comment' or 'veto'",
            )
            return
        action = raw_action.strip().lower()
        if action not in VALID_CHALLENGE_ACTIONS:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'action' must be 'comment' or 'veto'",
            )
            return

        raw_body = body_data.get("body")
        if not isinstance(raw_body, str) or not raw_body.strip():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'body' must be a non-empty string",
            )
            return
        body_text = raw_body.strip()
        if len(body_text) > MAX_CHALLENGE_BODY_CHARS:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                f"'body' must be at most {MAX_CHALLENGE_BODY_CHARS} characters",
            )
            return

        raw_author = body_data.get("author", "CIO")
        if not isinstance(raw_author, str) or not raw_author.strip():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'author' must be a non-empty string",
            )
            return
        author = raw_author.strip()
        if len(author) > MAX_CHALLENGE_AUTHOR_CHARS:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                f"'author' must be at most {MAX_CHALLENGE_AUTHOR_CHARS} characters",
            )
            return

        thread = self.server.store.get_thread_detail(thread_id)
        if thread is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Thread not found")
            return

        current_status = str(thread.get("status") or "").strip().upper()
        if action == "veto" and current_status == "EXECUTED":
            self._send_error_json(
                HTTPStatus.CONFLICT,
                "Cannot veto a thread that has already been executed",
            )
            return

        verdict = "CIO_VETO" if action == "veto" else "CIO_COMMENT"
        round_num = max(1, int(thread.get("current_round") or 1))
        revision_id = thread.get("latest_revision_id")

        reply_id = self.server.store.save_thread_reply(
            thread_id=thread_id,
            round_num=round_num,
            desk_id=author,
            verdict=verdict,
            revision_id=revision_id,
            rationale=body_text,
        )

        event_id: str | None = None
        if action == "comment" and current_status not in TERMINAL_THREAD_STATUSES:
            event_id = self.server.store.enqueue_thread_event(
                thread_id=thread_id,
                event_type="cio_challenge",
                target_desk_id=thread.get("originating_desk"),
                round_num=round_num,
                payload={"reply_id": reply_id, "author": author, "body": body_text},
                dedup_key=f"{thread_id}:cio_challenge:{reply_id}",
            )

        if action == "veto":
            existing_audit = thread.get("policy_audit")
            if isinstance(existing_audit, dict):
                updated_audit: dict[str, Any] = dict(existing_audit)
            elif existing_audit is None:
                updated_audit = {}
            else:
                updated_audit = {"prior_policy_audit": existing_audit}
            updated_audit["allowed"] = False
            updated_audit["cio_veto"] = {
                "vetoed": True,
                "author": author,
                "reason": body_text,
                "reply_id": reply_id,
                "round_num": round_num,
                "revision_id": revision_id,
                "vetoed_at": datetime.now(timezone.utc).isoformat(),
            }
            self.server.store.update_thread_status(
                thread_id=thread_id,
                status="KILLED",
                policy_audit=updated_audit,
            )

        updated = self.server.store.get_thread_detail(thread_id)
        formatted = _format_thread_detail(updated) if updated is not None else None
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "thread_id": thread_id,
                "action": action,
                "verdict": verdict,
                "reply_id": reply_id,
                "event_id": event_id,
                "status": formatted["status"] if formatted is not None else thread["status"],
                "thread": formatted,
            },
        )


def create_server(
    *,
    host: str | None = None,
    port: int | None = None,
    store: CouncilStore | None = None,
    db_url: str | None = None,
    trigger_fn: Callable[..., Any] | None = None,
    ic_trigger_fn: Callable[..., Any] | None = None,
    static_dir: Path | None = None,
    init_schema: bool = True,
) -> CouncilWebServer:
    """Create and configure a ``CouncilWebServer`` instance."""
    resolved_host = host or os.environ.get("TRADING_COUNCIL_UI_HOST") or DEFAULT_HOST
    if port is None:
        env_port = os.environ.get("TRADING_COUNCIL_UI_PORT")
        resolved_port = int(env_port) if env_port else DEFAULT_PORT
    else:
        resolved_port = int(port)

    if store is None:
        if db_url:
            resolved_store = CouncilStore(dsn=db_url)
        else:
            resolved_store = CouncilStore.from_env(default="sqlite:///trading_council.db")
    else:
        resolved_store = store

    if init_schema:
        resolved_store.init_schema()

    return CouncilWebServer(
        (resolved_host, resolved_port),
        store=resolved_store,
        trigger_fn=trigger_fn,
        ic_trigger_fn=ic_trigger_fn,
        static_dir=static_dir,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Trading Council v2 Discussion Board Web API & UI server",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("TRADING_COUNCIL_UI_HOST", DEFAULT_HOST),
        help=f"Bind host (default: {DEFAULT_HOST}, env: TRADING_COUNCIL_UI_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("TRADING_COUNCIL_UI_PORT", str(DEFAULT_PORT))),
        help=f"Bind port (default: {DEFAULT_PORT}, env: TRADING_COUNCIL_UI_PORT)",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="Database DSN (overrides COUNCIL_DATABASE_URL / DATABASE_URL)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running the Discussion Board web server."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parse_args(argv)
    server = create_server(host=args.host, port=args.port, db_url=args.db_url)
    bound_host, bound_port = server.server_address[:2]
    logger.info("Trading Council Discussion Board listening on http://%s:%s", bound_host, bound_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down Trading Council Discussion Board server")
    finally:
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
