"""End-to-end verification suite for Trading Council v3 (Slice 7B).

Exercises the complete v3 Investment Committee & Auto-Execution stack with
100% mocked external boundaries (zero live CLI invocations, zero live
brokerage writes, zero external network calls outside loopback):

1. Dynamic desk failover: degraded providers fail over to isolated
   same-provider subagent sessions with ``desk_runs`` audit persisted in
   ``CouncilStore``.
2. Research citation capture: ``ResearchToolkit`` backed by a real
   ``RobinhoodMCPConnector`` (with mocked ``MCPTransport``) attaches structured
   ``ResearchCitation`` artifacts to both memos and peer red-team replies.
3. Multi-round IC consensus loop: ``OPEN -> REVISE (peer follow-up) ->
   Memo v2 -> APPROVE (CONSENSUS_APPROVED)`` full persistence round-trip.
4. Fail-closed auto-execution: ``AutoExecutionPipeline`` +
   ``workflows/daily_council_pass.py`` across default dry-run, opt-in live
   execution, ``agentic_allowed=False`` fail-closed rejection, and
   ``PolicyEngine`` hard-limit rejections (``GOOGL`` ban & ``$400`` risk cap).
5. Upgraded Web UI & Threads API: ``/api/threads``, ``/api/threads/<id>``,
   ``POST /api/threads/<id>/challenge`` (CIO comment, veto, and ``409`` on
   ``EXECUTED`` thread veto), and HTML shell serving the v3 IC board.
6. Domain isolation check: AST scan asserting zero ``neuros`` imports
   anywhere under ``src/``.
"""

from __future__ import annotations

import ast
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import pytest

from src.connectors.robinhood_mcp import RobinhoodMCPConnector
from src.council_store import CouncilStore
from src.deliberation.ic_engine import InvestmentCommitteeEngine
from src.deliberation.providers import CLIProviderRunner, ProviderCallResult
from src.desks.registry import DeskRegistry
from src.desks.router import ProviderPoolRouter
from src.execution import LIVE_EXECUTION_ENV_VAR, AutoExecutionPipeline
from src.policy import AccountState
from src.research.toolkit import ResearchToolkit
from src.web.server import CouncilWebServer, create_server
from workflows.daily_council_pass import run_daily_council_pass

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Deterministic Mocks (100% offline, zero live brokerage writes)
# ---------------------------------------------------------------------------


class RecordingMockMCPTransport:
    """In-memory Robinhood MCP transport supporting all v3 research & order tools."""

    def __init__(
        self,
        *,
        agentic_allowed: bool = True,
        recent_orders: list[dict[str, Any]] | None = None,
        forbid_live_writes: bool = False,
    ) -> None:
        self.agentic_allowed = agentic_allowed
        self.recent_orders = list(recent_orders or [])
        self.forbid_live_writes = forbid_live_writes
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    @property
    def called_tools(self) -> list[str]:
        with self._lock:
            return [name for name, _ in self.calls]

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        args = dict(arguments or {})
        with self._lock:
            self.calls.append((tool_name, args))

        sym = str(args.get("symbol") or "NVDA").upper()

        # Portfolio & account tools
        if tool_name == "get_account":
            return {
                "account": {
                    "equity": 2500.0,
                    "cash": 2000.0,
                    "buying_power": 2000.0,
                    "account_nickname": "MCP",
                    "agentic_allowed": self.agentic_allowed,
                }
            }
        if tool_name == "get_positions":
            return {"positions": []}
        if tool_name == "get_recent_orders":
            return {"orders": list(self.recent_orders)}

        # Read-only research helpers (12 v3 MCP research tools)
        if tool_name == "get_financials":
            return {
                "financials": [
                    {
                        "period": "2026-Q3",
                        "revenue": 35_000_000_000.0,
                        "net_income": 18_000_000_000.0,
                        "eps": 0.85,
                        "free_cash_flow": 15_500_000_000.0,
                        "total_debt": 8_500_000_000.0,
                        "cash": 38_000_000_000.0,
                    }
                ]
            }
        if tool_name == "get_equity_fundamentals":
            return {
                "fundamentals": {
                    "symbol": sym,
                    "market_cap": 3_100_000_000_000.0,
                    "pe_ratio": 42.5,
                    "debt_to_equity": 0.22,
                    "sector": "Technology",
                    "industry": "Semiconductors",
                }
            }
        if tool_name == "get_sec_filing_index":
            return {
                "filings": [
                    {
                        "form_type": "10-Q",
                        "filing_date": "2026-11-20",
                        "accession": "0001-26-0001",
                    }
                ]
            }
        if tool_name == "get_sec_filing_facts":
            return {"symbol": sym, "facts": {"Revenues": 35_000_000_000.0}}
        if tool_name == "get_earnings_calendar":
            return {
                "events": [
                    {"symbol": sym, "report_date": "2027-02-24"},
                ]
            }
        if tool_name == "get_earnings_results":
            return {
                "results": [
                    {
                        "quarter": "2026-Q3",
                        "eps_actual": 0.85,
                        "eps_estimate": 0.78,
                        "surprise_pct": 8.97,
                    }
                ]
            }
        if tool_name == "get_equity_historicals":
            return {
                "historicals": [
                    {"close_price": 120.0, "high_price": 122.0, "low_price": 118.0},
                    {"close_price": 126.5, "high_price": 128.0, "low_price": 124.0},
                ]
            }
        if tool_name == "get_index_historicals":
            return {
                "historicals": [
                    {"close_price": 560.0, "high_price": 565.0, "low_price": 555.0},
                    {"close_price": 580.0, "high_price": 582.0, "low_price": 575.0},
                ]
            }
        if tool_name == "get_equity_quotes":
            syms = args.get("symbols") or [sym]
            if isinstance(syms, str):
                syms = [syms]
            return {
                "quotes": [
                    {
                        "symbol": str(s).upper(),
                        "last_trade_price": 126.5,
                        "bid_price": 126.45,
                        "ask_price": 126.55,
                        "volume": 45_000_000,
                    }
                    for s in syms
                ]
            }
        if tool_name == "get_option_chains":
            return {
                "expiration_dates": ["2027-02-19", "2027-03-19"],
                "contracts": [
                    {
                        "expiration_date": "2027-02-19",
                        "strike": 130.0,
                        "open_interest": 1450,
                        "implied_volatility": 0.44,
                        "bid": 4.20,
                        "ask": 4.35,
                    }
                ],
            }
        if tool_name == "run_scan":
            return {"results": [{"symbol": "NVDA", "score": 94.0}, {"symbol": "MSFT", "score": 88.0}]}
        if tool_name == "get_politician_trades":
            return {
                "trades": [
                    {
                        "symbol": sym,
                        "transaction_type": "purchase",
                        "transaction_date": "2026-12-10",
                    }
                ]
            }

        # Order review & placement tools
        if tool_name == "review_equity_order":
            return {
                "status": "reviewed",
                "approved": True,
                "symbol": sym,
                "side": args.get("side", "buy"),
                "estimated_cost": 150.0,
                "account_nickname": args.get("account_nickname", "MCP"),
            }
        if tool_name == "place_equity_order":
            if self.forbid_live_writes:
                raise AssertionError(
                    "SAFETY VIOLATION: place_equity_order must NEVER be called when forbid_live_writes=True"
                )
            return {
                "status": "queued",
                "order_id": f"rh-eq-{sym.lower()}-001",
                "symbol": sym,
                "side": args.get("side", "buy"),
            }
        if tool_name == "review_option_order":
            return {"status": "reviewed", "approved": True, "estimated_cost": 80.0}
        if tool_name == "place_option_order":
            if self.forbid_live_writes:
                raise AssertionError(
                    "SAFETY VIOLATION: place_option_order must NEVER be called when forbid_live_writes=True"
                )
            return {"status": "queued", "order_id": f"rh-opt-{sym.lower()}-001"}

        raise AssertionError(f"Unexpected MCP tool call: {tool_name!r} with {args!r}")


class ScriptedProviderRunner(CLIProviderRunner):
    """Deterministic CLIProviderRunner test double (zero external CLI subprocesses)."""

    def __init__(
        self,
        handler: Callable[[str, str], tuple[bool, str, str | None]],
        *,
        providers: Sequence[str] = ("gemini", "codex", "claude"),
    ) -> None:
        super().__init__(providers=providers)
        self._handler = handler
        self.invocations: list[tuple[str, str]] = []

    def invoke(
        self,
        provider: str,
        prompt: str,
        *,
        parser: Callable[[str], Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        self.invocations.append((provider, prompt))
        ok, raw_output, error = self._handler(provider, prompt)
        if not ok:
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output=raw_output,
                error=error or f"{provider} failed",
                duration_ms=10.0,
            )
        if parser is not None:
            try:
                parsed = parser(raw_output)
            except Exception as exc:
                return ProviderCallResult(
                    agent_name=provider,
                    ok=False,
                    parsed_payload=None,
                    raw_output=raw_output,
                    error=f"parse error: {exc}",
                    duration_ms=10.0,
                )
        else:
            parsed = raw_output
        return ProviderCallResult(
            agent_name=provider,
            ok=True,
            parsed_payload=parsed,
            raw_output=raw_output,
            error=None,
            duration_ms=14.0,
        )


def _fixed_clock() -> datetime:
    return datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)


def _extract_desk_from_prompt(prompt: str) -> str:
    marker = "[ISOLATED DESK SESSION: "
    idx = prompt.find(marker)
    assert idx != -1, f"Missing isolated desk header in prompt: {prompt[:120]}"
    rest = prompt[idx + len(marker) :]
    return rest.split(" |", 1)[0].strip()


def _make_memo_json(
    *,
    desk_id: str,
    version_num: int = 1,
    symbol: str = "NVDA",
    title: str = "NVDA AI Infrastructure Breakout",
    thesis: str = "Strong quarterly revenue growth with breakout above 125.",
    entry_price: float = 100.0,
    stop_price: float = 90.0,
    target_price: float = 125.0,
    quantity: float = 1.5,
    risk_usd: float = 15.0,
    changes_summary: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "memo_kind": "trade_pick",
        "version_num": version_num,
        "desk_id": desk_id,
        "title": title,
        "symbol": symbol,
        "thesis": thesis,
        "evidence": ["Q3 revenue $35B", "EPS beat +8.97%"],
        "trade_params": {
            "action": "buy",
            "asset_type": "stock",
            "sleeve": "active",
            "entry_price": entry_price,
            "stop_price": stop_price,
            "target_price": target_price,
            "quantity": quantity,
            "notional_usd": round(entry_price * quantity, 2),
            "risk_usd": risk_usd,
        },
        "bear_case": "Hyperscaler capex slowdown could compress forward multiples.",
        "citations": [
            {
                "tool": "get_financials",
                "symbol": symbol,
                "summary": "Q3 revenue $35B and $38B cash on hand.",
            }
        ],
    }
    if changes_summary is not None:
        payload["changes_summary"] = changes_summary
    return json.dumps(payload)


def _make_reply_json(
    *,
    desk_id: str,
    verdict: str,
    symbol: str = "NVDA",
    confidence: float = 0.82,
    rationale: str = "Independent verification complete.",
    gaps: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "desk_id": desk_id,
            "verdict": verdict,
            "confidence": confidence,
            "rationale": rationale,
            "gaps": gaps or [],
            "citations": [
                {
                    "source": "robinhood_mcp",
                    "ref": f"get_equity_fundamentals:{symbol}",
                    "claim": "Debt-to-equity 0.22; P/E 42.5",
                }
            ],
        }
    )


def _write_data_json(
    tmp_path: Path,
    *,
    equity: float = 2500.0,
    cash: float = 2000.0,
    agentic_allowed: bool = True,
    positions: list[dict[str, Any]] | None = None,
) -> Path:
    data_file = tmp_path / "data.json"
    data_file.write_text(
        json.dumps(
            {
                "account": {
                    "equity": equity,
                    "cash": cash,
                    "buying_power": cash,
                    "agentic_allowed": agentic_allowed,
                },
                "positions": list(positions or []),
                "strategies": [],
            }
        ),
        encoding="utf-8",
    )
    return data_file


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=dict(headers or {}),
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
def _running_server(store: CouncilStore) -> Iterator[tuple[CouncilWebServer, str]]:
    server = create_server(
        host="127.0.0.1",
        port=0,
        store=store,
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


def _build_two_round_ic_handler(
    *,
    symbol: str = "NVDA",
    title: str = "NVDA AI Infrastructure Breakout",
    risk_usd: float = 15.0,
    degraded_providers: dict[str, str] | None = None,
) -> Callable[[str, str], tuple[bool, str, str | None]]:
    """Scripted handler driving OPEN -> REVISE (Round 1) -> Memo v2 -> APPROVE (Round 2)."""
    degraded = dict(degraded_providers or {})

    def handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        if provider in degraded:
            return False, "", degraded[provider]

        desk_id = _extract_desk_from_prompt(prompt)

        if "IC Memo Origination (v1)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=1,
                    symbol=symbol,
                    title=title,
                    risk_usd=risk_usd,
                ),
                None,
            )

        if "IC Memo Revision (v2)" in prompt:
            return (
                True,
                _make_memo_json(
                    desk_id=desk_id,
                    version_num=2,
                    symbol=symbol,
                    title=title,
                    thesis=f"{symbol} revised thesis with verified balance sheet and tightened stop.",
                    stop_price=92.0,
                    risk_usd=risk_usd,
                    changes_summary="Verified debt-to-equity (0.22) and tightened stop from 90.0 to 92.0.",
                ),
                None,
            )

        if "Adversarial Red-Team Review" in prompt:
            if '"version_num": 1' in prompt:
                if desk_id in ("risk_red_team", "fundamental_balance_sheet"):
                    return (
                        True,
                        _make_reply_json(
                            desk_id=desk_id,
                            verdict="REVISE",
                            symbol=symbol,
                            confidence=0.74,
                            rationale="Need balance sheet debt check and tighter stop level.",
                            gaps=["Verify balance sheet debt and tighten stop level"],
                        ),
                        None,
                    )
                return (
                    True,
                    _make_reply_json(
                        desk_id=desk_id,
                        verdict="APPROVE",
                        symbol=symbol,
                        confidence=0.81,
                        rationale="Macro catalyst window looks favorable.",
                    ),
                    None,
                )
            return (
                True,
                _make_reply_json(
                    desk_id=desk_id,
                    verdict="APPROVE",
                    symbol=symbol,
                    confidence=0.90,
                    rationale="Memo v2 resolves all Round 1 gaps cleanly.",
                ),
                None,
            )

        raise AssertionError(f"Unexpected prompt for desk {desk_id!r}")

    return handler


# ---------------------------------------------------------------------------
# 1. Dynamic Desk Failover + Isolated Same-Provider Subagent Audit
# ---------------------------------------------------------------------------


def test_e2e_dynamic_desk_failover_same_provider_subagent_and_audit() -> None:
    """Degraded providers fail over to isolated same-provider subagent sessions persisted in desk_runs."""
    store = CouncilStore(":memory:")
    store.init_schema()
    transport = RecordingMockMCPTransport(forbid_live_writes=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    # Two of three providers are degraded; all logical desks must fail over to `claude`
    # as fresh-context isolated subagent sessions.
    degraded = {
        "gemini": "HTTP 429 rate limit exceeded",
        "codex": "insufficient_quota: billing limit reached",
    }
    runner = ScriptedProviderRunner(
        _build_two_round_ic_handler(symbol="MSFT", title="MSFT Cloud Margin", degraded_providers=degraded)
    )
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    snapshot = {"equity": 2500.0, "positions": [{"symbol": "MSFT", "qty": 2}]}
    orig = engine.run_origination(
        snapshot,
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="e2e-failover",
    )
    assert len(orig.threads) == 1
    tid = orig.threads[0].thread_id

    rounds = engine.run_revision_loop(tid, run_date="2026-12-30", seed="e2e-failover")
    assert len(rounds) == 2

    detail = store.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"

    desk_runs = detail["desk_runs"]
    assert len(desk_runs) >= 4
    # Every successful desk run executed on the surviving provider (`claude`)
    completed_runs = [r for r in desk_runs if r["status"] in ("ok", "completed")]
    assert len(completed_runs) >= 4
    assert all(r["physical_provider"] == "claude" for r in completed_runs)

    # At least one desk failed over from a degraded provider and ran as a same-provider subagent
    subagent_runs = [r for r in completed_runs if r["is_same_provider_subagent"]]
    assert len(subagent_runs) >= 1
    failover_runs = [r for r in completed_runs if r["failover_from"] in ("gemini", "codex")]
    assert len(failover_runs) >= 1
    assert any(
        "rate_limit" in (r["failover_reason"] or "").lower()
        or "quota" in (r["failover_reason"] or "").lower()
        for r in failover_runs
    )

    # Every invocation sent to `claude` carried an isolated fresh-context desk header
    claude_prompts = [p for prov, p in runner.invocations if prov == "claude"]
    assert len(claude_prompts) >= 4
    for prompt in claude_prompts:
        assert "[ISOLATED DESK SESSION:" in prompt
        assert "fresh-context subagent]" in prompt

    store.close()


# ---------------------------------------------------------------------------
# 2. Research Citation Capture (Memos + Peer Red-Team Replies)
# ---------------------------------------------------------------------------


def test_e2e_research_citation_capture_on_memos_and_red_team_replies() -> None:
    """ResearchToolkit gathers mocked Robinhood MCP evidence and attaches citations to memos & replies."""
    store = CouncilStore(":memory:")
    store.init_schema()
    transport = RecordingMockMCPTransport(forbid_live_writes=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    runner = ScriptedProviderRunner(_build_two_round_ic_handler(symbol="NVDA"))
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )

    orig = engine.run_origination(
        {"equity": 2500.0, "watchlist": ["NVDA"]},
        desks=["fundamental_balance_sheet"],
        run_date="2026-12-30",
        seed="e2e-citations",
    )
    assert len(orig.threads) == 1
    tid = orig.threads[0].thread_id
    rev1_id = orig.threads[0].revision_id

    # Verify read-only MCP research tools were actually invoked via RobinhoodMCPConnector
    called = set(transport.called_tools)
    assert "get_financials" in called
    assert "get_equity_fundamentals" in called
    assert "place_equity_order" not in called

    # Run Round 1 peer red-team review
    rt_round = engine.run_red_team_round(tid, run_date="2026-12-30", seed="e2e-citations")
    assert rt_round.citations_saved > 0

    detail = store.get_thread_detail(tid)
    assert detail is not None
    citations = detail["citations"]
    assert len(citations) >= 2

    # Separate memo-level citations (reply_id is None) and peer red-team reply citations
    memo_citations = [c for c in citations if c["revision_id"] == rev1_id and c["reply_id"] is None]
    reply_ids = {r["reply_id"] for r in detail["replies"]}
    reply_citations = [c for c in citations if c["reply_id"] in reply_ids]

    assert len(memo_citations) >= 1
    assert len(reply_citations) >= 1

    # Verify structured ResearchCitation schema fields persisted intact
    for cit in memo_citations + reply_citations:
        assert cit["tool"]
        assert cit["symbol"] == "NVDA"
        assert cit["captured_at"]
        assert cit["key_metrics"] is None or isinstance(cit["key_metrics"], dict)
        assert isinstance(cit["summary"], str) and cit["summary"].strip()

    # Toolkit-captured citations carry populated key_metrics dicts on both memos and peer replies
    assert any(isinstance(c["key_metrics"], dict) and c["key_metrics"] for c in memo_citations)
    assert any(isinstance(c["key_metrics"], dict) and c["key_metrics"] for c in reply_citations)

    store.close()


# ---------------------------------------------------------------------------
# 3. Multi-Round IC Consensus Loop (OPEN -> REVISE -> Memo v2 -> APPROVE)
# ---------------------------------------------------------------------------


def test_e2e_multi_round_ic_consensus_loop_open_revise_v2_approve(tmp_path: Path) -> None:
    """Full persistence round-trip across OPEN -> IN_REVISION -> Memo v2 -> CONSENSUS_APPROVED."""
    db_path = tmp_path / "ic_loop.db"
    store = CouncilStore(dsn=f"sqlite:///{db_path}")
    store.init_schema()
    store.save_ic_memory(
        outcome="LESSON",
        summary="Confirm balance sheet leverage before sizing semiconductor longs.",
        symbol="NVDA",
        lessons=["Verify debt-to-equity ratio"],
        tags=["semis"],
    )

    transport = RecordingMockMCPTransport(forbid_live_writes=True)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=False)
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    runner = ScriptedProviderRunner(_build_two_round_ic_handler(symbol="NVDA"))
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=3,
    )

    # Stage 1: Origination -> OPEN + Memo v1
    orig = engine.run_origination(
        {"equity": 2500.0, "watchlist": ["NVDA"]},
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="e2e-loop",
    )
    assert orig.ic_memory_count == 1
    assert len(orig.threads) == 1
    tid = orig.threads[0].thread_id

    after_orig = store.get_thread_detail(tid)
    assert after_orig is not None
    assert after_orig["status"] == "OPEN"
    assert [r["version_num"] for r in after_orig["revisions"]] == [1]

    # Stage 2 & 3: Revision loop -> Round 1 REVISE -> Memo v2 -> Round 2 APPROVE
    rounds = engine.run_revision_loop(tid, run_date="2026-12-30", seed="e2e-loop")
    assert len(rounds) == 2
    assert rounds[0].round_num == 1
    assert rounds[0].evaluation.next_status == "IN_REVISION"
    assert any(r.verdict == "REVISE" for r in rounds[0].replies)

    assert rounds[1].round_num == 2
    assert rounds[1].evaluation.next_status == "CONSENSUS_APPROVED"
    assert all(r.verdict == "APPROVE" for r in rounds[1].replies)
    store.close()

    # Re-open SQLite from disk to confirm full durable persistence round-trip
    reopened = CouncilStore(dsn=f"sqlite:///{db_path}")
    detail = reopened.get_thread_detail(tid)
    assert detail is not None
    assert detail["status"] == "CONSENSUS_APPROVED"
    assert detail["current_round"] == 2
    assert [r["version_num"] for r in detail["revisions"]] == [1, 2]
    assert detail["revisions"][1]["changes_summary"]
    assert {r["round_num"] for r in detail["replies"]} == {1, 2}
    assert len(detail["citations"]) >= 2
    assert len(detail["desk_runs"]) >= 5
    reopened.close()


# ---------------------------------------------------------------------------
# 4. Fail-Closed Auto-Execution + workflows/daily_council_pass.py
# ---------------------------------------------------------------------------


class TestE2EFailClosedAutoExecution:
    def _originate_and_approve(
        self,
        store: CouncilStore,
        connector: RobinhoodMCPConnector,
        *,
        symbol: str = "NVDA",
        risk_usd: float = 15.0,
        stop_after_origination: bool = False,
    ) -> tuple[InvestmentCommitteeEngine, str]:
        toolkit = ResearchToolkit(connector, clock=_fixed_clock)
        registry = DeskRegistry()
        runner = ScriptedProviderRunner(
            _build_two_round_ic_handler(symbol=symbol, title=f"{symbol} Swing", risk_usd=risk_usd)
        )
        router = ProviderPoolRouter(runner=runner, registry=registry)
        engine = InvestmentCommitteeEngine(
            desk_registry=registry,
            router=router,
            research_toolkit=toolkit,
            store=store,
            max_rounds=3,
        )
        orig = engine.run_origination(
            {"equity": 2500.0, "watchlist": [symbol]},
            desks=["quant_technicals"],
            run_date="2026-12-30",
            seed=f"exec-{symbol}",
        )
        tid = orig.threads[0].thread_id
        if not stop_after_origination:
            engine.run_revision_loop(tid, run_date="2026-12-30", seed=f"exec-{symbol}")
        return engine, tid

    def test_default_safe_dry_run_via_daily_council_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(LIVE_EXECUTION_ENV_VAR, raising=False)
        data_file = _write_data_json(tmp_path)
        store = CouncilStore(":memory:")
        store.init_schema()
        transport = RecordingMockMCPTransport(agentic_allowed=True, forbid_live_writes=True)
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        _engine, tid = self._originate_and_approve(store, connector, symbol="NVDA")
        assert store.get_thread_detail(tid)["status"] == "CONSENSUS_APPROVED"

        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
        )
        content = rec["content"]
        assert rec["metadata"]["v3_ic"] is True
        assert content["dry_run"] is True
        assert len(content["v3_executions"]) == 1
        assert content["v3_executions"][0]["thread_id"] == tid
        assert content["v3_executions"][0]["status"] == "dry_run_reviewed"
        assert content["v3_executions"][0]["thread_status"] == "CONSENSUS_APPROVED"
        assert "review_equity_order" in transport.called_tools
        assert "place_equity_order" not in transport.called_tools
        store.close()

    def test_live_execution_path_review_then_place_via_daily_council_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        data_file = _write_data_json(tmp_path)
        store = CouncilStore(":memory:")
        store.init_schema()
        transport = RecordingMockMCPTransport(agentic_allowed=True, forbid_live_writes=False)
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        # Start from an OPEN thread so daily_council_pass drives revision -> live execution
        engine, tid = self._originate_and_approve(
            store, connector, symbol="NVDA", stop_after_origination=True
        )
        assert store.get_thread_detail(tid)["status"] == "OPEN"

        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
            ic_engine=engine,
            v3_mode=True,
        )
        content = rec["content"]
        assert content["dry_run"] is False
        assert len(content["v3_revisions"]) == 1
        assert content["v3_revisions"][0]["final_status"] == "CONSENSUS_APPROVED"
        assert len(content["v3_executions"]) == 1
        exec_item = content["v3_executions"][0]
        assert exec_item["thread_id"] == tid
        assert exec_item["status"] == "executed"
        assert exec_item["thread_status"] == "EXECUTED"

        # Verify strict review -> place ordering
        tools = transport.called_tools
        assert "review_equity_order" in tools
        assert "place_equity_order" in tools
        assert tools.index("review_equity_order") < tools.index("place_equity_order")

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "EXECUTED"
        assert detail["policy_audit"]["allowed"] is True
        assert detail["execution_audit"]["status"] == "executed"
        assert detail["execution_audit"]["dry_run"] is False
        store.close()

    def test_fail_closed_rejection_when_agentic_allowed_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        # Even if stale data.json claims agentic_allowed=True, live MCP get_account wins
        data_file = _write_data_json(tmp_path, agentic_allowed=True)
        store = CouncilStore(":memory:")
        store.init_schema()
        transport = RecordingMockMCPTransport(agentic_allowed=False, forbid_live_writes=True)
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        _engine, tid = self._originate_and_approve(store, connector, symbol="MSFT")

        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
        )
        content = rec["content"]
        assert len(content["v3_executions"]) == 1
        exec_item = content["v3_executions"][0]
        assert exec_item["thread_id"] == tid
        assert exec_item["status"] == "rejected_agentic_not_allowed"
        assert exec_item["allowed"] is False
        assert exec_item["agentic_allowed"] is False
        assert exec_item["thread_status"] == "CONSENSUS_APPROVED"
        assert "get_account" in transport.called_tools
        assert "place_equity_order" not in transport.called_tools
        store.close()

    def test_fail_closed_rejection_when_policy_engine_blocks_hard_limits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
        data_file = _write_data_json(tmp_path)
        store = CouncilStore(":memory:")
        store.init_schema()
        transport = RecordingMockMCPTransport(agentic_allowed=True, forbid_live_writes=True)
        connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)

        # 1) Banned ticker GOOGL via daily_council_pass
        _engine, googl_tid = self._originate_and_approve(store, connector, symbol="GOOGL")
        rec = run_daily_council_pass(
            run_date="2026-12-30",
            data_json_path=str(data_file),
            store=store,
            connector=connector,
        )
        googl_exec = rec["content"]["v3_executions"][0]
        assert googl_exec["thread_id"] == googl_tid
        assert googl_exec["status"] == "rejected_policy"
        assert googl_exec["allowed"] is False
        assert "review_equity_order" not in transport.called_tools
        assert "place_equity_order" not in transport.called_tools

        googl_detail = store.get_thread_detail(googl_tid)
        assert googl_detail is not None
        assert googl_detail["policy_audit"]["allowed"] is False
        assert any("GOOGL" in str(v) for v in googl_detail["policy_audit"]["violations"])

        # 2) $400 active risk cap breach via AutoExecutionPipeline
        _engine2, cap_tid = self._originate_and_approve(
            store, connector, symbol="AMD", risk_usd=75.0
        )
        pipeline = AutoExecutionPipeline(store=store, connector=connector)
        outcome = pipeline.execute_thread(
            cap_tid,
            AccountState(equity_usd=2500.0, open_active_risk_usd=360.0, open_active_positions=2),
            trade_date=date(2026, 12, 30),
        )
        assert outcome.status == "rejected_policy"
        assert outcome.allowed is False
        assert outcome.thread_status == "CONSENSUS_APPROVED"
        assert "review_equity_order" not in transport.called_tools
        assert "place_equity_order" not in transport.called_tools
        store.close()


# ---------------------------------------------------------------------------
# 5. Upgraded Web UI & Threads API (Full E2E with CIO Challenge/Veto & 409)
# ---------------------------------------------------------------------------


def test_e2e_web_ui_and_threads_api_with_cio_challenge_veto_and_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serve live v3 IC threads through CouncilWebServer and verify API, CIO actions, and HTML UI."""
    monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / 'v3_web_e2e.db'}")
    store.init_schema()

    transport = RecordingMockMCPTransport(agentic_allowed=True, forbid_live_writes=False)
    connector = RobinhoodMCPConnector(transport=transport, live_writes_enabled=True)
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()

    # Thread 1 (NVDA): runs full IC loop + live auto-execution -> EXECUTED
    runner_nvda = ScriptedProviderRunner(_build_two_round_ic_handler(symbol="NVDA"))
    engine_nvda = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=ProviderPoolRouter(runner=runner_nvda, registry=registry),
        research_toolkit=toolkit,
        store=store,
    )
    nvda_tid = engine_nvda.run_origination(
        {"equity": 2500.0, "watchlist": ["NVDA"]},
        desks=["quant_technicals"],
        run_date="2026-12-30",
        seed="web-nvda",
    ).threads[0].thread_id
    engine_nvda.run_revision_loop(nvda_tid, run_date="2026-12-30", seed="web-nvda")
    pipeline = AutoExecutionPipeline(store=store, connector=connector)
    exec_outcome = pipeline.execute_thread(
        nvda_tid,
        AccountState(equity_usd=2500.0, open_active_risk_usd=0.0, open_active_positions=0),
        trade_date=date(2026, 12, 30),
    )
    assert exec_outcome.thread_status == "EXECUTED"

    # Thread 2 (MSFT): runs full IC loop -> CONSENSUS_APPROVED (not yet executed)
    runner_msft = ScriptedProviderRunner(
        _build_two_round_ic_handler(symbol="MSFT", title="MSFT Enterprise Growth")
    )
    engine_msft = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=ProviderPoolRouter(runner=runner_msft, registry=registry),
        research_toolkit=toolkit,
        store=store,
    )
    msft_tid = engine_msft.run_origination(
        {"equity": 2500.0, "watchlist": ["MSFT"]},
        desks=["fundamental_balance_sheet"],
        run_date="2026-12-30",
        seed="web-msft",
    ).threads[0].thread_id
    engine_msft.run_revision_loop(msft_tid, run_date="2026-12-30", seed="web-msft")

    with _running_server(store) as (_server, base_url):
        # 1. HTML shell serves v3 IC board with tightened CSP & zero external CDNs
        status, headers, raw_html = _http_request(base_url, "/", method="GET")
        assert status == 200
        assert "text/html" in headers.get("Content-Type", "")
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "default-src 'self'" in headers.get("Content-Security-Policy", "")
        html = raw_html.decode("utf-8")
        assert "https://" not in html
        assert "http://" not in html
        assert ".innerHTML" not in html
        assert "IC Research Threads" in html
        assert "/api/threads" in html
        assert "Veto & Kill Thread" in html

        # 2. GET /api/threads & query filters
        status, _hdrs, listing = _http_json(base_url, "/api/threads")
        assert status == 200
        assert listing["count"] == 2
        assert {t["thread_id"] for t in listing["threads"]} == {nvda_tid, msft_tid}

        status, _hdrs, exec_only = _http_json(base_url, "/api/threads?status=EXECUTED&symbol=NVDA")
        assert status == 200
        assert [t["thread_id"] for t in exec_only["threads"]] == [nvda_tid]

        # 3. GET /api/threads/<id> exposes full v3 artifacts
        status, _hdrs, nvda_detail = _http_json(base_url, f"/api/threads/{nvda_tid}")
        assert status == 200
        assert nvda_detail["status"] == "EXECUTED"
        assert [r["version_num"] for r in nvda_detail["revisions"]] == [1, 2]
        assert len(nvda_detail["replies"]) >= 2
        assert len(nvda_detail["citations"]) >= 2
        assert len(nvda_detail["desk_runs"]) >= 4
        assert nvda_detail["policy_audit"]["allowed"] is True
        assert nvda_detail["execution_audit"]["status"] == "executed"

        # 4. POST /api/threads/<id>/challenge -> CIO comment + veto on CONSENSUS_APPROVED thread
        status, _hdrs, comment_resp = _http_json(
            base_url,
            f"/api/threads/{msft_tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Check Azure capex guidance before entry.",
                "author": "CIO",
            },
        )
        assert status == 200
        assert comment_resp["verdict"] == "CIO_COMMENT"
        assert comment_resp["status"] == "CONSENSUS_APPROVED"

        status, _hdrs, veto_resp = _http_json(
            base_url,
            f"/api/threads/{msft_tid}/challenge",
            method="POST",
            payload={
                "action": "veto",
                "body": "Pause new software exposure ahead of CPI.",
                "author": "Murari (CIO)",
            },
        )
        assert status == 200
        assert veto_resp["verdict"] == "CIO_VETO"
        assert veto_resp["status"] == "KILLED"

        status, _hdrs, msft_after = _http_json(base_url, f"/api/threads/{msft_tid}")
        assert status == 200
        assert msft_after["status"] == "KILLED"
        assert msft_after["policy_audit"]["cio_veto"]["vetoed"] is True

        # 5. POST /api/threads/<executed_id>/challenge -> 409 on veto, 200 on comment
        pre_replies_count = len(nvda_detail["replies"])
        status, _hdrs, veto_err = _http_json(
            base_url,
            f"/api/threads/{nvda_tid}/challenge",
            method="POST",
            payload={
                "action": "veto",
                "body": "Too late to veto an executed fill.",
                "author": "CIO",
            },
        )
        assert status == 409
        assert "executed" in veto_err["error"].lower()

        status, _hdrs, nvda_after_veto = _http_json(base_url, f"/api/threads/{nvda_tid}")
        assert status == 200
        assert nvda_after_veto["status"] == "EXECUTED"
        assert len(nvda_after_veto["replies"]) == pre_replies_count

        status, _hdrs, post_comment = _http_json(
            base_url,
            f"/api/threads/{nvda_tid}/challenge",
            method="POST",
            payload={
                "action": "comment",
                "body": "Post-fill note: trail stop to breakeven at +1R.",
                "author": "CIO",
            },
        )
        assert status == 200
        assert post_comment["verdict"] == "CIO_COMMENT"
        assert post_comment["status"] == "EXECUTED"

    store.close()


# ---------------------------------------------------------------------------
# 6. Domain Isolation Check (Zero `neuros` Imports Under src/)
# ---------------------------------------------------------------------------


def test_e2e_domain_isolation_zero_neuros_imports_in_src() -> None:
    """AST scan asserting zero `neuros` imports anywhere under src/."""
    src_dir = REPO_ROOT / "src"
    py_files = sorted(src_dir.rglob("*.py"))
    assert len(py_files) > 0

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "neuros" or alias.name.startswith("neuros."):
                        violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "neuros" or mod.startswith("neuros."):
                    violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: from {mod} import ...")

    assert violations == [], f"Domain isolation violated — forbidden neuros imports: {violations}"
