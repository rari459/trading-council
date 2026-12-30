"""Discussion Board HTTP JSON API and static UI server for Trading Council v2.

Uses Python stdlib ``http.server.ThreadingHTTPServer`` with zero external
dependencies and zero ``neuros`` imports.

Endpoints
---------
- ``GET /`` / ``HEAD /`` -> Serves ``src/web/static/index.html``
- ``GET /health`` / ``HEAD /health`` -> ``{"ok": true, "sessions_count": <int>, "trigger_running": <bool>}``
- ``GET /api/sessions?limit=20`` -> Recent council sessions with summary counts
- ``GET /api/sessions/<session_id>`` -> Full 3-round session detail
- ``POST /api/sessions/trigger`` -> Async on-demand session trigger (202 / 409)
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

from src.council_store import CouncilStore
from src.deliberation.engine import required_consensus_approvals

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 33107
DEFAULT_SESSIONS_LIMIT = 20
MAX_SESSIONS_LIMIT = 200
MAX_REQUEST_BODY_BYTES = 64 * 1024  # 64 KiB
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


class _TriggerCoordinator:
    """Thread-safe coordinator preventing overlapping on-demand council runs."""

    def __init__(
        self,
        store: CouncilStore,
        trigger_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._store = store
        self._trigger_fn = trigger_fn or _default_trigger_session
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
                    "error": "A council session is already running",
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
                    logger.exception("Background council trigger failed (session_id=%s)", session_id)
                    error_msg = "Council session execution failed"
                finally:
                    with self._lock:
                        self._running = False
                        self._last_session_id = resolved_sid
                        self._active_session_id = None
                        self._last_error = error_msg

            thread = threading.Thread(
                target=_runner,
                name=f"council-trigger-{session_id[:8]}",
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
    """ThreadingHTTPServer holding shared CouncilStore and trigger coordinator."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: CouncilStore,
        *,
        trigger_fn: Callable[..., Any] | None = None,
        static_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.trigger_coordinator = _TriggerCoordinator(store=store, trigger_fn=trigger_fn)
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

    def _handle_trigger_session(self) -> None:
        raw_len = self.headers.get("Content-Length")
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if raw_len is None and transfer_encoding is not None and transfer_encoding.strip():
            self.close_connection = True
            self._send_error_json(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required; Transfer-Encoding is not supported",
            )
            return

        body_data: dict[str, Any] = {}
        if raw_len is not None:
            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
                return
            if content_length < 0:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
                return
            if content_length > MAX_REQUEST_BODY_BYTES:
                self._send_error_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    "Request body too large",
                )
                return
            if content_length > 0:
                raw_bytes = self.rfile.read(content_length)
                try:
                    parsed_body = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid JSON request body")
                    return
                if not isinstance(parsed_body, dict):
                    self._send_error_json(
                        HTTPStatus.BAD_REQUEST,
                        "Request body must be a JSON object",
                    )
                    return
                body_data = parsed_body

        dry_run = body_data.get("dry_run", True)
        if not isinstance(dry_run, bool):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "'dry_run' must be a boolean")
            return

        trigger_source = body_data.get("trigger_source", "web_ui")
        if not isinstance(trigger_source, str) or not trigger_source.strip():
            self._send_error_json(
                HTTPStatus.BAD_REQUEST,
                "'trigger_source' must be a non-empty string",
            )
            return
        trigger_source = trigger_source.strip()

        run_date = body_data.get("run_date")
        cleaned_run_date: str | None = None
        if run_date is not None:
            if not isinstance(run_date, str) or not run_date.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be an ISO-8601 YYYY-MM-DD string",
                )
                return
            cleaned_run_date = run_date.strip()
            if len(cleaned_run_date) != 10 or not _ISO_DATE_RE.fullmatch(cleaned_run_date):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be an ISO-8601 YYYY-MM-DD string",
                )
                return
            try:
                date.fromisoformat(cleaned_run_date)
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "'run_date' must be a valid ISO-8601 YYYY-MM-DD date",
                )
                return

        accepted, payload = self.server.trigger_coordinator.start_async(
            dry_run=dry_run,
            trigger_source=trigger_source,
            run_date=cleaned_run_date,
        )
        status = HTTPStatus.ACCEPTED if accepted else HTTPStatus.CONFLICT
        self._send_json(status, payload)


def create_server(
    *,
    host: str | None = None,
    port: int | None = None,
    store: CouncilStore | None = None,
    db_url: str | None = None,
    trigger_fn: Callable[..., Any] | None = None,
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
