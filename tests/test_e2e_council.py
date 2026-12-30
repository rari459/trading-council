"""End-to-end integration tests for Trading Council v2 pipeline and hosting assets.

Exercises the complete v2 stack with 100% mocked external boundaries:
- 100% mocked CLI providers via ``CLIProviderRunner(command_executor=...)``
- 100% mocked Robinhood MCP transport via ``RobinhoodMCPConnector(transport=...)``
- Real SQLite ``CouncilStore``
- Live ephemeral ``ThreadingHTTPServer`` (``CouncilWebServer``)
- ZERO live brokerage orders and ZERO network calls outside loopback.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import pytest

from src.connectors.portfolio_sync import load_portfolio_snapshot
from src.connectors.robinhood_mcp import RobinhoodMCPConnector
from src.council_store import CouncilStore
from src.deliberation.engine import DeliberationEngine
from src.deliberation.providers import CLIProviderRunner
from src.web.server import CouncilWebServer, create_server
from workflows.daily_council_pass import _policy_check, _run_deliberation_pass

REPO_ROOT = Path(__file__).resolve().parent.parent
_PEER_PROPOSALS_RE = re.compile(
    r"Peer Proposals to Critique:\s*```json\s*(\[.*?\])\s*```",
    re.DOTALL,
)


# ---------------------------------------------------------------------------
# HTTP & Server Test Helpers
# ---------------------------------------------------------------------------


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
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


@contextmanager
def _running_server(
    store: CouncilStore,
    *,
    trigger_fn: Callable[..., Any],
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
        server.trigger_coordinator.wait_for_idle(timeout=5.0)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Mock Robinhood MCP Transport (100% offline, fail-closed audit)
# ---------------------------------------------------------------------------


class RecordingMockMCPTransport:
    """In-memory Robinhood MCP transport that records every tool invocation."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        args = dict(arguments or {})
        with self._lock:
            self.calls.append((tool_name, args))

        if tool_name == "get_account":
            return {
                "equity": 1000.0,
                "cash": 820.0,
                "buying_power": 820.0,
                "account_nickname": "MCP",
            }
        if tool_name == "get_positions":
            return {"positions": []}
        if tool_name == "get_recent_orders":
            return {"orders": []}
        if tool_name == "review_equity_order":
            return {
                "status": "reviewed",
                "approved": True,
                "symbol": args.get("symbol"),
                "side": args.get("side"),
                "estimated_cost": 180.0,
                "account_nickname": args.get("account_nickname", "MCP"),
            }
        if tool_name in ("place_equity_order", "place_option_order"):
            raise AssertionError(
                f"SAFETY VIOLATION: live order tool {tool_name!r} must NEVER be called in E2E dry-run tests!"
            )
        raise AssertionError(f"Unexpected MCP tool call: {tool_name!r}")


# ---------------------------------------------------------------------------
# Mock 3-Agent CLI Provider Executor (gemini, codex, claude)
# ---------------------------------------------------------------------------


def _build_mock_cli_executor() -> Callable[
    [Sequence[str], str | None, float], subprocess.CompletedProcess[str]
]:
    """Return a deterministic mock CLI executor for Round 1 & Round 2."""
    round1_pitches: dict[str, list[dict[str, Any]]] = {
        "gemini": [
            {
                "agent_name": "gemini",
                "ticker": "AAPL",
                "side": "buy",
                "sleeve": "active",
                "instrument": "stock",
                "thesis": "Clean breakout above 20-day resistance with tight risk.",
                "entry_price": 180.0,
                "stop_price": 170.0,
                "target_price": 200.0,
                "notional_usd": 180.0,
                "risk_usd": 10.0,
                "horizon": "2-4 weeks",
            }
        ],
        "codex": [
            {
                "agent_name": "codex",
                "ticker": "GOOGL",
                "side": "buy",
                "sleeve": "active",
                "instrument": "stock",
                "thesis": "Momentum pullback in mega-cap search leader.",
                "entry_price": 190.0,
                "stop_price": 180.0,
                "target_price": 210.0,
                "notional_usd": 190.0,
                "risk_usd": 10.0,
                "horizon": "2-3 weeks",
            }
        ],
        "claude": [
            {
                "agent_name": "claude",
                "ticker": "NVDA",
                "side": "buy",
                "sleeve": "active",
                "instrument": "stock",
                "thesis": "Oversized semiconductor swing exceeding $400 risk cap.",
                "entry_price": 140.0,
                "stop_price": 80.0,
                "target_price": 200.0,
                "notional_usd": 420.0,
                "risk_usd": 420.0,
                "horizon": "3-6 weeks",
            }
        ],
    }

    # Peer voting matrix:
    # - AAPL (gemini): codex=APPROVE, claude=APPROVE -> 3/3 consensus -> Policy ALLOW -> dry-run review
    # - GOOGL (codex): gemini=APPROVE, claude=REJECT -> 2/3 consensus -> Policy BLOCK (banned_ticker)
    # - NVDA (claude): gemini=APPROVE, codex=REJECT  -> 2/3 consensus -> Policy BLOCK (active risk > $400)
    vote_matrix: dict[tuple[str, str], tuple[str, float, str, str]] = {
        ("codex", "AAPL"): (
            "APPROVE",
            0.85,
            "Tight stop and clean active-sleeve sizing.",
            "Strong risk/reward within $400 cap.",
        ),
        ("claude", "AAPL"): (
            "APPROVE",
            0.80,
            "No imminent earnings gap; risk is bounded at $10.",
            "Asymmetry justifies entry.",
        ),
        ("gemini", "GOOGL"): (
            "APPROVE",
            0.70,
            "Technically attractive setup, delegating restriction check to PolicyEngine.",
            "Testing deterministic policy enforcement on consensus-passing banned ticker.",
        ),
        ("claude", "GOOGL"): (
            "REJECT",
            0.98,
            "GOOGL is explicitly banned under COUNCIL.md protected core.",
            "Must be blocked by policy.",
        ),
        ("gemini", "NVDA"): (
            "APPROVE",
            0.65,
            "Strong trend, though risk sizing looks aggressive.",
            "Testing deterministic PolicyEngine active-risk cap enforcement.",
        ),
        ("codex", "NVDA"): (
            "REJECT",
            0.92,
            "$420 risk exceeds the $400 account-wide active risk ceiling.",
            "Position is over-sized.",
        ),
    }

    def _executor(
        cmd: Sequence[str],
        input_text: str | None,
        timeout_seconds: float,
    ) -> subprocess.CompletedProcess[str]:
        _ = timeout_seconds
        binary = cmd[0]
        assert binary in ("gemini", "codex", "claude"), f"Unexpected CLI binary: {binary!r}"
        prompt = input_text if input_text is not None else cmd[-1]

        if "Round 1: Pitch" in prompt:
            payload = round1_pitches[binary]
            return subprocess.CompletedProcess(
                args=list(cmd),
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )

        if "Round 2 (Cross-Critique & Vote)" in prompt:
            match = _PEER_PROPOSALS_RE.search(prompt)
            assert match is not None, f"Could not find peer proposals JSON in Round 2 prompt for {binary}"
            peer_proposals = json.loads(match.group(1))
            votes: list[dict[str, Any]] = []
            for prop in peer_proposals:
                ticker = str(prop["ticker"]).upper()
                verdict, confidence, critique, rationale = vote_matrix[(binary, ticker)]
                votes.append(
                    {
                        "proposal_id": prop["proposal_id"],
                        "voter_agent": binary,
                        "verdict": verdict,
                        "confidence": confidence,
                        "critique": critique,
                        "rationale": rationale,
                    }
                )
            return subprocess.CompletedProcess(
                args=list(cmd),
                returncode=0,
                stdout=json.dumps(votes),
                stderr="",
            )

        raise AssertionError(f"Unrecognized prompt phase for {binary}: {prompt[:120]!r}")

    return _executor


# ---------------------------------------------------------------------------
# 1. Full v2 Pipeline E2E Integration Test
# ---------------------------------------------------------------------------


def test_full_v2_pipeline_e2e_dry_run_via_http_trigger(tmp_path: Path) -> None:
    """Trigger -> 3-agent deliberation -> PolicyEngine -> fail-closed dry-run MCP -> HTTP API."""
    db_path = tmp_path / "e2e_council.db"
    data_json_path = tmp_path / "data.json"
    data_json_path.write_text(
        json.dumps(
            {
                "account": {"equity": 1000.0, "cash": 820.0},
                "positions": [],
                "closed": [],
                "trades": [],
                "strategies": [],
            }
        ),
        encoding="utf-8",
    )

    store = CouncilStore(dsn=f"sqlite:///{db_path}")
    store.init_schema()
    mock_transport = RecordingMockMCPTransport()
    connector = RobinhoodMCPConnector(
        transport=mock_transport,
        live_writes_enabled=False,
    )
    providers = CLIProviderRunner(command_executor=_build_mock_cli_executor())
    engine = DeliberationEngine(providers=providers, store=store)

    def e2e_trigger_fn(
        *,
        store: CouncilStore,
        dry_run: bool,
        trigger_source: str,
        run_date: str | None,
    ) -> str:
        resolved_date = run_date or "2026-12-30"
        snapshot = load_portfolio_snapshot(
            data_json_path,
            live_sync=True,
            connector=connector,
        )
        policy_res = _policy_check(snapshot)
        pass_result = _run_deliberation_pass(
            resolved_date=resolved_date,
            positions_data=snapshot,
            policy_result=policy_res,
            execute_live=not dry_run,
            live_sync=True,
            connector=connector,
            store=store,
            engine=engine,
            trigger_source=trigger_source,
        )
        return str(pass_result["deliberation"]["session_id"])

    try:
        with _running_server(store, trigger_fn=e2e_trigger_fn) as (server, base_url):
            # 1. Trigger session via POST /api/sessions/trigger (dry-run)
            status, trigger_resp = _http_json(
                base_url,
                "/api/sessions/trigger",
                method="POST",
                payload={
                    "dry_run": True,
                    "trigger_source": "e2e_test",
                    "run_date": "2026-12-30",
                },
            )
            assert status == 202, f"Expected 202 Accepted, got {status}: {trigger_resp}"
            assert trigger_resp["accepted"] is True
            assert trigger_resp["dry_run"] is True

            # Wait for background deliberation + dry-run execution to finish
            assert server.trigger_coordinator.wait_for_idle(timeout=10.0) is True
            coord_status = server.trigger_coordinator.status_snapshot()
            assert coord_status["last_error"] is None
            session_id = coord_status["last_session_id"]
            assert isinstance(session_id, str) and session_id

            # 2. Verify fail-closed MCP transport calls (review called once for AAPL; place NEVER called)
            called_tools = [name for name, _ in mock_transport.calls]
            assert "review_equity_order" in called_tools
            assert "place_equity_order" not in called_tools
            assert "place_option_order" not in called_tools

            review_calls = [args for name, args in mock_transport.calls if name == "review_equity_order"]
            assert len(review_calls) == 1
            assert review_calls[0]["symbol"] == "AAPL"
            assert review_calls[0]["side"] == "buy"

            # 3. Verify GET /health
            h_status, health = _http_json(base_url, "/health")
            assert h_status == 200
            assert health == {
                "ok": True,
                "sessions_count": 1,
                "trigger_running": False,
            }

            # 4. Verify GET /api/sessions returns persisted summary counts
            list_status, list_payload = _http_json(base_url, "/api/sessions?limit=10")
            assert list_status == 200
            assert len(list_payload["sessions"]) == 1
            sess_summary = list_payload["sessions"][0]
            assert sess_summary["id"] == session_id
            assert sess_summary["run_date"] == "2026-12-30"
            assert sess_summary["status"] == "completed"
            assert sess_summary["trigger_source"] == "e2e_test"
            assert sess_summary["counts"] == {
                "proposals": 3,
                "consensus_passed": 3,
                "policy_allowed": 1,
                "executions": 1,
            }

            # 5. Verify GET /api/sessions/<id> returns complete pitches, critiques, votes, verdicts, executions
            detail_status, detail = _http_json(base_url, f"/api/sessions/{session_id}")
            assert detail_status == 200
            assert detail["id"] == session_id
            assert detail["counts"] == sess_summary["counts"]

            proposals_by_ticker = {p["ticker"]: p for p in detail["proposals"]}
            assert set(proposals_by_ticker.keys()) == {"AAPL", "GOOGL", "NVDA"}

            # AAPL: 3/3 consensus, Policy ALLOWED, 1 dry-run reviewed execution record
            aapl = proposals_by_ticker["AAPL"]
            assert aapl["agent_name"] == "gemini"
            assert aapl["consensus_passed"] is True
            assert len(aapl["critiques"]) == 2
            assert {c["reviewer_agent"] for c in aapl["critiques"]} == {"codex", "claude"}
            assert len(aapl["votes"]) == 2
            assert all(v["verdict"] == "APPROVE" for v in aapl["votes"])
            assert aapl["policy_verdict"]["allowed"] is True
            assert aapl["policy_verdict"]["violations"] == []
            assert aapl["policy_verdict"]["consensus_approvals"] == 3
            assert aapl["policy_verdict"]["consensus_total"] == 3
            assert len(aapl["execution_records"]) == 1
            exec_rec = aapl["execution_records"][0]
            assert exec_rec["ticker"] == "AAPL"
            assert exec_rec["side"] == "buy"
            assert exec_rec["dry_run"] is True
            assert exec_rec["status"] == "dry_run_reviewed"
            assert exec_rec["review_payload"]["approved"] is True
            assert exec_rec["place_payload"] is None

            # GOOGL: 2/3 consensus, Policy BLOCKED (banned_ticker), 0 execution records
            googl = proposals_by_ticker["GOOGL"]
            assert googl["agent_name"] == "codex"
            assert googl["consensus_passed"] is True
            assert len(googl["critiques"]) == 2
            assert len(googl["votes"]) == 2
            assert googl["policy_verdict"]["allowed"] is False
            googl_rules = {v["rule"] for v in googl["policy_verdict"]["violations"]}
            assert "banned_ticker" in googl_rules
            assert googl["execution_records"] == []

            # NVDA: 2/3 consensus, Policy BLOCKED (active risk cap > $400), 0 execution records
            nvda = proposals_by_ticker["NVDA"]
            assert nvda["agent_name"] == "claude"
            assert nvda["consensus_passed"] is True
            assert len(nvda["critiques"]) == 2
            assert len(nvda["votes"]) == 2
            assert nvda["policy_verdict"]["allowed"] is False
            nvda_rules = {v["rule"] for v in nvda["policy_verdict"]["violations"]}
            assert any("risk" in rule for rule in nvda_rules), f"Expected risk violation, got {nvda_rules}"
            assert nvda["execution_records"] == []
    finally:
        store.close()


def test_e2e_fail_closed_blocks_live_place_when_connector_live_writes_disabled(tmp_path: Path) -> None:
    """Even if dry_run=False is requested, live_writes_enabled=False prevents place_*_order."""
    db_path = tmp_path / "e2e_fail_closed.db"
    store = CouncilStore(dsn=f"sqlite:///{db_path}")
    store.init_schema()
    mock_transport = RecordingMockMCPTransport()
    connector = RobinhoodMCPConnector(
        transport=mock_transport,
        live_writes_enabled=False,
    )
    providers = CLIProviderRunner(command_executor=_build_mock_cli_executor())
    engine = DeliberationEngine(providers=providers, store=store)

    snapshot = {
        "account": {"equity": 1000.0, "cash": 820.0},
        "positions": [],
        "strategies": [],
    }
    try:
        pass_result = _run_deliberation_pass(
            resolved_date="2026-12-30",
            positions_data=snapshot,
            policy_result=_policy_check(snapshot),
            execute_live=True,  # Explicitly attempt live write against disabled connector
            live_sync=False,
            connector=connector,
            store=store,
            engine=engine,
            trigger_source="e2e_fail_closed_test",
        )
        called_tools = [name for name, _ in mock_transport.calls]
        assert "place_equity_order" not in called_tools
        assert "place_option_order" not in called_tools

        executions = pass_result["executions"]
        assert len(executions) == 1
        assert executions[0]["ticker"] == "AAPL"
        assert executions[0]["allowed"] is True
        assert executions[0]["dry_run"] is True
        assert executions[0]["status"] == "dry_run_reviewed"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Domain Isolation: Zero `neuros` Imports in `src/`
# ---------------------------------------------------------------------------


def test_src_contains_zero_neuros_imports_across_all_modules() -> None:
    """Verify every module under src/ (including all v2 modules) has zero `neuros` imports."""
    src_dir = REPO_ROOT / "src"
    py_files = sorted(src_dir.rglob("*.py"))
    rel_paths = {p.relative_to(REPO_ROOT).as_posix() for p in py_files}

    expected_v2_modules = {
        "src/policy.py",
        "src/council_store.py",
        "src/connectors/robinhood_mcp.py",
        "src/connectors/portfolio_sync.py",
        "src/deliberation/providers.py",
        "src/deliberation/engine.py",
        "src/web/server.py",
    }
    missing = expected_v2_modules - rel_paths
    assert not missing, f"Missing expected v2 modules under src/: {sorted(missing)}"

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), f"{path} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("neuros"), f"{path} imports from {mod}"


# ---------------------------------------------------------------------------
# 3. Runtime Hosting Assets Verification (`deploy/`)
# ---------------------------------------------------------------------------


def test_systemd_service_unit_directives() -> None:
    service_path = REPO_ROOT / "deploy" / "trading-council-ui.service"
    assert service_path.is_file()
    content = service_path.read_text(encoding="utf-8")

    required_lines = [
        "ExecStart=/opt/neuros/venv/bin/python3 -m src.web.server --host 127.0.0.1 --port 33107",
        "EnvironmentFile=-/etc/neuros/trading-council.env",
        "Restart=on-failure",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateDevices=yes",
    ]
    for line in required_lines:
        assert line in content, f"Missing systemd directive {line!r} in {service_path}"


def test_tailscale_serve_script_dry_run_and_syntax() -> None:
    script_path = REPO_ROOT / "deploy" / "tailscale-serve.sh"
    assert script_path.is_file()

    syntax = subprocess.run(
        ["bash", "-n", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, f"bash -n failed: {syntax.stderr}"

    default_run = subprocess.run(
        ["bash", str(script_path), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert default_run.returncode == 0, default_run.stderr
    assert (
        "tailscale serve --bg --https=33107 http://127.0.0.1:33107"
        in default_run.stdout
    )

    custom_run = subprocess.run(
        [
            "bash",
            str(script_path),
            "--dry-run",
            "--https-port",
            "8443",
            "--port",
            "33107",
            "--path",
            "/council",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert custom_run.returncode == 0, custom_run.stderr
    assert (
        "tailscale serve --bg --https=8443 --set-path=/council http://127.0.0.1:33107"
        in custom_run.stdout
    )

    invalid_port = subprocess.run(
        ["bash", str(script_path), "--dry-run", "--https-port", "99999"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert invalid_port.returncode == 2


def test_docker_compose_ui_service_definition() -> None:
    compose_path = REPO_ROOT / "deploy" / "docker-compose.trading-council.yaml"
    assert compose_path.is_file()
    raw = compose_path.read_text(encoding="utf-8")

    # Verify YAML parses cleanly if PyYAML is available, and assert key fields.
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict)
        services = parsed["services"]
        assert "trading-council-scheduler" in services
        assert "trading-council-ui" in services
        ui = services["trading-council-ui"]
        assert ui["command"] == ["python", "-m", "src.web.server", "--host", "0.0.0.0", "--port", "33107"]
        assert any("33107" in str(p) and str(p).endswith(":33107") for p in ui["ports"])
        assert "/health" in " ".join(str(x) for x in ui["healthcheck"]["test"])
        env = ui["environment"]
        assert "db:5432/neuros" in env["DATABASE_URL"]
        assert "db:5432/neuros" in env["COUNCIL_DATABASE_URL"]
    else:
        assert "trading-council-ui:" in raw
        assert "33107:33107" in raw
        assert "/health" in raw
        assert "db:5432/neuros" in raw
