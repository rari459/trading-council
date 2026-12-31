"""End-to-end verification suite for Trading Council v3.1 (Slice 6).

Exercises the complete event-driven subscribed thread deliberation and guarded
execution stack with 100% mocked external boundaries (zero live CLI calls,
zero live brokerage writes, zero external network calls outside loopback):

1. Full Event-Driven Multi-Round Loop:
   - Origination creates thread + Memo v1 + subscribes author/peers/specialists
     + enqueues ``memo_posted`` events.
   - ``ThreadEventDispatcher.process_pending_events(...)`` drains ``memo_posted``
     -> peer desks run independent research (``ResearchToolkit``) and post cited
     ``RedTeamReply`` (``REVISE`` quorum) -> enqueues ``revision_requested``.
   - Next drain processes ``revision_requested`` -> originating desk wakes, runs
     targeted follow-up research, posts Memo v2 -> enqueues round-2 ``memo_posted``.
   - Next drain processes round-2 ``memo_posted`` -> peers re-verify and post
     ``APPROVE`` -> thread hits ``CONSENSUS_APPROVED`` -> enqueues
     ``consensus_approved``.
   - Next drain processes ``consensus_approved``:
     * During US regular market hours: runs fail-closed ``AutoExecutionPipeline``
       (verifying ``PolicyEngine`` + ``TRADING_COUNCIL_LIVE_EXECUTION`` +
       ``agentic_allowed`` + ``review_*`` -> ``place_*`` with mocked transport).
     * Outside US regular market hours: records ``queued_for_market_open: True``
       without failing or placing an order.
2. CIO Challenge Wakeup (Web API -> Dispatcher -> Revision):
   - ``POST /api/threads/<id>/challenge`` (``action="comment"``) enqueues
     ``cio_challenge``, ``GET /api/threads/<id>`` exposes subscriptions, pending
     event, and live ``deliberation_activity``, and ``ThreadEventDispatcher``
     wakes the originating desk to publish Memo v2 addressing the challenge.
3. Strict Loop Guards & Multi-Round Configurability:
   - ``dedup_key`` idempotency: re-enqueueing identical
     ``(thread_id, round_num, desk_id, event_type)`` events is a no-op and never
     causes duplicate desk runs.
   - Configurable loop cap: both explicit ``max_rounds=3`` and
     ``TRADING_COUNCIL_MAX_ROUNDS=4`` terminate cleanly at the configured cap
     with ``KILLED`` status, an ``ic_memory`` lesson, and zero runaway events.
   - Multi-round support beyond v3: with default ``DEFAULT_MAX_ROUNDS=8`` and
     ``MAX_VERSION_NUM=10``, threads progress cleanly to Memo v4+ and reach
     ``CONSENSUS_APPROVED``.
4. Safety & Domain Isolation:
   - AST scan asserting zero ``neuros`` imports anywhere under ``src/``.
   - ``src/policy.py`` remains strictly fail-closed on hard ``COUNCIL.md`` limits.
"""

from __future__ import annotations

import ast
import json
import re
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
from src.deliberation.ic_models import (
    DEFAULT_MAX_ROUNDS,
    MAX_ROUNDS_ENV_VAR,
    MAX_VERSION_NUM,
    resolve_max_rounds,
)
from src.deliberation.providers import CLIProviderRunner, ProviderCallResult
from src.deliberation.thread_dispatcher import (
    ThreadEventDispatcher,
    US_EASTERN_TZ,
    is_us_equity_market_open,
)
from src.desks.registry import DeskRegistry
from src.desks.router import ProviderPoolRouter
from src.execution import LIVE_EXECUTION_ENV_VAR, AutoExecutionPipeline
from src.policy import AccountState, OrderIntent, PolicyEngine
from src.research.toolkit import ResearchToolkit
from src.web.server import CouncilWebServer, create_server

REPO_ROOT = Path(__file__).resolve().parent.parent

# Deterministic Eastern timestamps for US regular equity market hours testing:
# Wednesday 2026-12-30 10:30 ET (open) and 20:00 ET (closed / after-hours).
MARKET_OPEN_ET = datetime(2026, 12, 30, 10, 30, tzinfo=US_EASTERN_TZ)
MARKET_CLOSED_ET = datetime(2026, 12, 30, 20, 0, tzinfo=US_EASTERN_TZ)


# ---------------------------------------------------------------------------
# Deterministic Mocks (100% offline, zero live brokerage writes)
# ---------------------------------------------------------------------------


class RecordingMockMCPTransport:
    """In-memory Robinhood MCP transport covering research + order tools."""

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

        # Account & portfolio tools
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
        if tool_name in ("get_recent_orders", "get_open_orders"):
            return {"orders": list(self.recent_orders)}

        # Read-only research helpers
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
            return {"events": [{"symbol": sym, "report_date": "2027-02-24"}]}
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
            return {
                "results": [
                    {"symbol": "NVDA", "score": 94.0},
                    {"symbol": "MSFT", "score": 88.0},
                ]
            }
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
                "estimated_cost": 125.0,
                "account_nickname": args.get("account_nickname", "MCP"),
            }
        if tool_name == "place_equity_order":
            if self.forbid_live_writes:
                raise AssertionError(
                    "SAFETY VIOLATION: place_equity_order must NEVER be called when forbid_live_writes=True"
                )
            return {
                "status": "queued",
                "order_id": f"rh-eq-{sym.lower()}-v31",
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
            return {"status": "queued", "order_id": f"rh-opt-{sym.lower()}-v31"}

        raise AssertionError(f"Unexpected MCP tool call: {tool_name!r} with {args!r}")


class ScriptedProviderRunner(CLIProviderRunner):
    """Deterministic CLIProviderRunner double recording every LLM invocation."""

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
                error=error or "scripted failure",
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
            duration_ms=10.0,
        )


_FIXED_ISO = "2026-12-30T15:30:00+00:00"


def _fixed_clock() -> datetime:
    return datetime(2026, 12, 30, 15, 30, tzinfo=timezone.utc)


def _extract_desk_id(prompt: str) -> str:
    m = re.search(r"desk_id=([a-z0-9_]+)", prompt)
    if m:
        return m.group(1)
    m = re.search(r'"desk_id":\s*"([a-z0-9_]+)"', prompt)
    if m:
        return m.group(1)
    raise AssertionError(f"Could not extract desk_id from prompt:\n{prompt[:400]}")


def _extract_memo_version(prompt: str) -> int:
    m = re.search(r"Memo v(\d+)", prompt)
    if m:
        return int(m.group(1))
    m = re.search(r"version_num=(\d+)", prompt)
    if m:
        return int(m.group(1))
    return 1


def _make_trade_params(symbol: str = "NVDA", *, stop_price: float = 112.0) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "action": "buy",
        "asset_type": "stock",
        "quantity": 1,
        "order_type": "limit",
        "limit_price": 125.0,
        "entry_price": 125.0,
        "stop_price": stop_price,
        "target_price": 152.0,
        "notional_usd": 125.0,
        "risk_usd": round(125.0 - stop_price, 2),
        "sleeve": "active",
        "time_in_force": "gfd",
    }


def _memo_json(
    desk_id: str,
    version_num: int,
    *,
    symbol: str = "NVDA",
    title: str | None = None,
    thesis: str | None = None,
    changes_summary: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "desk_id": desk_id,
        "memo_kind": "trade_pick",
        "title": title or f"Long {symbol} AI Semiconductor Compounder (v{version_num})",
        "symbol": symbol,
        "thesis": thesis
        or (
            f"{symbol} semiconductor data-center revenue expansion with $15.5B quarterly FCF "
            f"and disciplined risk sizing (memo v{version_num})."
        ),
        "evidence": [
            "Q3 revenue $35B with $15.5B FCF and 0.22 D/E",
            "Next earnings 2027-02-24 (>3 weeks away)",
        ],
        "trade_params": _make_trade_params(
            symbol,
            stop_price=112.0 if version_num == 1 else 115.0,
        ),
        "bear_case": "Hyperscaler capex digestion or export restriction headline risk.",
        "citations": [
            {
                "tool": "get_financials",
                "symbol": symbol,
                "captured_at": _FIXED_ISO,
                "summary": f"{symbol} Q3 revenue $35B, FCF $15.5B.",
                "key_metrics": {"revenue": 35_000_000_000.0, "free_cash_flow": 15_500_000_000.0},
            }
        ],
    }
    if version_num > 1:
        payload["changes_summary"] = (
            changes_summary
            or f"Tightened stop and addressed peer/CIO gaps in revision v{version_num}."
        )
    return json.dumps(payload)


def _reply_json(
    desk_id: str,
    verdict: str,
    *,
    symbol: str = "NVDA",
    gaps: Sequence[str] = (),
    rationale: str | None = None,
) -> str:
    return json.dumps(
        {
            "desk_id": desk_id,
            "verdict": verdict,
            "confidence": 0.86 if verdict == "APPROVE" else 0.79,
            "rationale": rationale
            or f"{desk_id} independent research verification -> {verdict}.",
            "gaps": list(gaps),
            "citations": [
                {
                    "tool": "get_equity_fundamentals",
                    "symbol": symbol,
                    "captured_at": _FIXED_ISO,
                    "summary": f"{desk_id} verified {symbol} P/E 42.5x and D/E 0.22.",
                    "key_metrics": {"pe_ratio": 42.5, "debt_to_equity": 0.22},
                }
            ],
        }
    )


def _build_multi_round_handler(
    *,
    symbol: str = "NVDA",
    approve_on_version: int | None = 2,
    revision_prompt_log: list[str] | None = None,
) -> Callable[[str, str], tuple[bool, str, str | None]]:
    """Return a deterministic provider handler supporting arbitrary revision counts.

    - Origination prompts return Memo v1.
    - Peer red-team prompts return ``APPROVE`` when the memo version reaches
      ``approve_on_version`` (if not ``None``), otherwise ``REVISE`` with concrete gaps.
    - Revision prompts return Memo ``v+1`` and optionally record the prompt text.
    """

    def _handler(provider: str, prompt: str) -> tuple[bool, str, str | None]:
        _ = provider
        desk_id = _extract_desk_id(prompt)

        # Peer red-team prompt
        if "verdict" in prompt and "REVISE" in prompt and "APPROVE" in prompt:
            version = _extract_memo_version(prompt)
            if approve_on_version is not None and version >= approve_on_version:
                return (
                    True,
                    _reply_json(
                        desk_id,
                        "APPROVE",
                        symbol=symbol,
                        rationale=f"{desk_id} verified Memo v{version} fixes and approves.",
                    ),
                    None,
                )
            return (
                True,
                _reply_json(
                    desk_id,
                    "REVISE",
                    symbol=symbol,
                    gaps=[
                        f"Verify {symbol} stop distance and earnings buffer for round {version}",
                        f"Stress-test gross margin sensitivity (round {version})",
                    ],
                    rationale=f"{desk_id} requests targeted follow-up on Memo v{version}.",
                ),
                None,
            )

        # Revision prompt (targeted v+1)
        if "changes_summary" in prompt or "prior memo" in prompt.lower() or "Revise" in prompt:
            if revision_prompt_log is not None:
                revision_prompt_log.append(prompt)
            # Determine next version from prompt ("Memo vN" -> N+1, or explicit target)
            m_target = re.search(r"version\s+v?(\d+)", prompt, flags=re.IGNORECASE)
            prior_ver = _extract_memo_version(prompt)
            next_ver = max(prior_ver + 1, int(m_target.group(1))) if m_target else prior_ver + 1
            next_ver = min(next_ver, MAX_VERSION_NUM)
            changes = (
                f"Addressed CIO challenge and peer gaps in Memo v{next_ver}."
                if "CIO" in prompt
                else f"Tightened stop and verified earnings/margin sensitivity in Memo v{next_ver}."
            )
            return (
                True,
                _memo_json(
                    desk_id,
                    next_ver,
                    symbol=symbol,
                    changes_summary=changes,
                ),
                None,
            )

        # Origination prompt (Memo v1)
        return (True, _memo_json(desk_id, 1, symbol=symbol), None)

    return _handler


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
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), json.loads(err.read().decode("utf-8"))


@contextmanager
def _running_server(store: CouncilStore) -> Iterator[tuple[CouncilWebServer, str]]:
    server = create_server(host="127.0.0.1", port=0, store=store, init_schema=True)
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


def _make_stack(
    tmp_path: Path,
    db_name: str,
    *,
    handler: Callable[[str, str], tuple[bool, str, str | None]],
    agentic_allowed: bool = True,
    forbid_live_writes: bool = False,
    live_writes_enabled: bool = True,
    engine_max_rounds: int | None = None,
    dispatcher_max_rounds: int | None = None,
) -> tuple[
    CouncilStore,
    RecordingMockMCPTransport,
    ScriptedProviderRunner,
    InvestmentCommitteeEngine,
    ThreadEventDispatcher,
]:
    store = CouncilStore(dsn=f"sqlite:///{tmp_path / db_name}")
    store.init_schema()
    transport = RecordingMockMCPTransport(
        agentic_allowed=agentic_allowed,
        forbid_live_writes=forbid_live_writes,
    )
    connector = RobinhoodMCPConnector(
        transport=transport,
        live_writes_enabled=live_writes_enabled,
    )
    toolkit = ResearchToolkit(connector, clock=_fixed_clock)
    registry = DeskRegistry()
    runner = ScriptedProviderRunner(handler)
    router = ProviderPoolRouter(runner=runner, registry=registry)
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
        max_rounds=engine_max_rounds,
    )
    pipeline = AutoExecutionPipeline(store=store, connector=connector)
    dispatcher = ThreadEventDispatcher(
        store=store,
        ic_engine=engine,
        auto_executor=pipeline,
        max_rounds=dispatcher_max_rounds,
        account_state_fn=lambda: AccountState(
            equity_usd=2500.0,
            open_active_risk_usd=0.0,
            open_active_positions=0,
        ),
    )
    return store, transport, runner, engine, dispatcher


# ---------------------------------------------------------------------------
# 1. Full Event-Driven Multi-Round Loop (Market Hours Live Execution)
# ---------------------------------------------------------------------------


def test_e2e_event_driven_multi_round_loop_and_market_hours_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Origination -> peer REVISE -> Memo v2 -> peer APPROVE -> market-hours auto-execution."""
    monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
    assert is_us_equity_market_open(MARKET_OPEN_ET) is True

    store, transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_live.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=2),
        agentic_allowed=True,
        forbid_live_writes=False,
        live_writes_enabled=True,
    )

    try:
        # Stage 1: Origination creates thread + Memo v1 + subscribes author/peers/specialists + enqueues memo_posted
        orig = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-e2e-live",
            emit_events=True,
        )
        assert len(orig.threads) == 1
        tid = orig.threads[0].thread_id

        detail_r1 = store.get_thread_detail(tid)
        assert detail_r1 is not None
        assert detail_r1["status"] == "OPEN"
        assert detail_r1["current_round"] == 1
        assert [r["version_num"] for r in detail_r1["revisions"]] == [1]

        subs = detail_r1["subscriptions"]
        sub_roles = {s["desk_id"]: s["role"] for s in subs}
        assert sub_roles["fundamental_balance_sheet"] == "author"
        for core_peer in ("macro_catalyst", "quant_technicals", "risk_red_team"):
            assert sub_roles[core_peer] == "peer"
        # Specialist (sector_specialist) matched by semiconductor/AI thesis
        subscribed_peers = [
            s["desk_id"] for s in subs if s["role"] in ("peer", "specialist")
        ]
        assert "sector_specialist" in subscribed_peers
        assert len(subscribed_peers) >= 4

        pending_r1 = store.list_thread_events(tid, statuses=["pending"])
        assert len(pending_r1) == len(subscribed_peers)
        assert all(ev["event_type"] == "memo_posted" and ev["round_num"] == 1 for ev in pending_r1)
        assert {ev["target_desk_id"] for ev in pending_r1} == set(subscribed_peers)

        # Drain 1: Process round-1 memo_posted -> peers run independent research & post REVISE -> revision_requested
        calls_before_peers = len(transport.calls)
        batch_1 = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_1.claimed == len(subscribed_peers)
        assert batch_1.completed == len(subscribed_peers)
        assert batch_1.failed == 0
        assert batch_1.desk_calls == len(subscribed_peers)
        # Peer desks executed read-only research tools via ResearchToolkit
        assert len(transport.calls) > calls_before_peers

        detail_after_r1 = store.get_thread_detail(tid)
        assert detail_after_r1 is not None
        assert detail_after_r1["status"] == "IN_REVISION"
        r1_replies = [r for r in detail_after_r1["replies"] if r["round_num"] == 1]
        assert len(r1_replies) == len(subscribed_peers)
        assert all(r["verdict"] == "REVISE" for r in r1_replies)
        # Peer replies have persisted research citations attached
        peer_citations = [c for c in detail_after_r1["citations"] if c.get("reply_id") is not None]
        assert len(peer_citations) >= len(subscribed_peers)

        pending_rev = store.list_thread_events(tid, statuses=["pending"])
        assert len(pending_rev) == 1
        assert pending_rev[0]["event_type"] == "revision_requested"
        assert pending_rev[0]["target_desk_id"] == "fundamental_balance_sheet"
        assert pending_rev[0]["round_num"] == 1

        # Drain 2: Process revision_requested -> author wakes, runs follow-up research, posts Memo v2, enqueues round-2 memo_posted
        calls_before_revision = len(transport.calls)
        batch_2 = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_2.claimed == 1
        assert batch_2.completed == 1
        assert batch_2.failed == 0
        assert batch_2.desk_calls == 1
        assert batch_2.events[0].action == "revision_published"
        assert len(transport.calls) > calls_before_revision

        detail_v2 = store.get_thread_detail(tid)
        assert detail_v2 is not None
        assert detail_v2["current_round"] == 2
        assert [r["version_num"] for r in detail_v2["revisions"]] == [1, 2]
        assert detail_v2["revisions"][-1]["changes_summary"]

        pending_r2 = store.list_thread_events(tid, statuses=["pending"])
        assert len(pending_r2) == len(subscribed_peers)
        assert all(ev["event_type"] == "memo_posted" and ev["round_num"] == 2 for ev in pending_r2)

        # Drain 3: Process round-2 memo_posted -> peers re-verify & post APPROVE -> CONSENSUS_APPROVED
        batch_3 = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_3.claimed == len(subscribed_peers)
        assert batch_3.completed == len(subscribed_peers)
        assert batch_3.failed == 0
        assert batch_3.desk_calls == len(subscribed_peers)

        detail_approved = store.get_thread_detail(tid)
        assert detail_approved is not None
        assert detail_approved["status"] == "CONSENSUS_APPROVED"
        r2_replies = [r for r in detail_approved["replies"] if r["round_num"] == 2]
        assert len(r2_replies) == len(subscribed_peers)
        assert all(r["verdict"] == "APPROVE" for r in r2_replies)

        pending_exec = store.list_thread_events(tid, statuses=["pending"])
        assert len(pending_exec) == 1
        assert pending_exec[0]["event_type"] == "consensus_approved"
        assert pending_exec[0]["round_num"] == 2

        # Drain 4: Process consensus_approved during US market hours -> AutoExecutionPipeline
        batch_4 = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_4.claimed == 1
        assert batch_4.completed == 1
        assert batch_4.failed == 0
        assert batch_4.events[0].action == "execution_completed"

        detail_exec = store.get_thread_detail(tid)
        assert detail_exec is not None
        assert detail_exec["status"] == "EXECUTED"
        assert detail_exec["policy_audit"]["allowed"] is True
        assert detail_exec["execution_audit"]["status"] == "executed"
        assert detail_exec["execution_audit"]["dry_run"] is False

        # Verify fail-closed order sequence on mocked transport: get_account -> review_* -> place_*
        tools = transport.called_tools
        assert "get_account" in tools
        assert "review_equity_order" in tools
        assert "place_equity_order" in tools
        assert tools.index("review_equity_order") < tools.index("place_equity_order")

        # Drain 5: Zero runaway events remain
        batch_5 = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_5.claimed == 0
        assert batch_5.desk_calls == 0
    finally:
        store.close()


def test_e2e_consensus_approved_outside_market_hours_queues_without_placing_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside US market hours, consensus_approved marks queued_for_market_open=True with zero broker writes."""
    monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")
    assert is_us_equity_market_open(MARKET_CLOSED_ET) is False

    store, transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_after_hours.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=1),
        agentic_allowed=True,
        forbid_live_writes=True,  # Hard assertion: place_* must NEVER be called
        live_writes_enabled=True,
    )

    try:
        tid = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-after-hours",
            emit_events=True,
        ).threads[0].thread_id

        # Drain round-1 memo_posted -> immediate CONSENSUS_APPROVED -> enqueues consensus_approved
        batch_1 = dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
        assert batch_1.failed == 0
        assert store.get_thread_detail(tid)["status"] == "CONSENSUS_APPROVED"

        # Drain consensus_approved outside market hours -> queued_for_market_open: True
        batch_2 = dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
        assert batch_2.claimed == 1
        assert batch_2.completed == 1
        assert batch_2.failed == 0
        assert batch_2.events[0].action == "execution_queued_for_market_open"

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["execution_audit"]["queued_for_market_open"] is True
        assert detail["execution_audit"]["status"] == "queued_for_market_open"
        assert "review_equity_order" not in transport.called_tools
        assert "place_equity_order" not in transport.called_tools
    finally:
        store.close()


def test_e2e_consensus_approved_blocks_when_agentic_allowed_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even during market hours with LIVE_EXECUTION=1, agentic_allowed=False fails closed before place_*."""
    monkeypatch.setenv(LIVE_EXECUTION_ENV_VAR, "1")

    store, transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_agentic_blocked.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=1),
        agentic_allowed=False,
        forbid_live_writes=True,
        live_writes_enabled=True,
    )

    try:
        tid = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-agentic-blocked",
            emit_events=True,
        ).threads[0].thread_id

        dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        batch_exec = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert batch_exec.claimed == 1
        assert batch_exec.completed == 1
        assert batch_exec.failed == 0

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert "place_equity_order" not in transport.called_tools
        assert "review_equity_order" not in transport.called_tools
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. CIO Challenge Wakeup (Web API -> Dispatcher -> Revision)
# ---------------------------------------------------------------------------


def test_e2e_cio_challenge_api_to_dispatcher_revision_wakeup(tmp_path: Path) -> None:
    """POST /api/threads/<id>/challenge enqueues cio_challenge; GET exposes activity; dispatcher wakes author."""
    revision_prompts: list[str] = []
    store, _transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_cio_challenge.db",
        handler=_build_multi_round_handler(
            symbol="NVDA",
            approve_on_version=2,
            revision_prompt_log=revision_prompts,
        ),
        forbid_live_writes=True,
    )

    try:
        # Originate thread with emit_events=False so the only pending event is the CIO challenge
        tid = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-cio-challenge",
            emit_events=False,
        ).threads[0].thread_id

        challenge_text = "Verify Blackwell gross margin sensitivity and tighten stop before sizing up."
        with _running_server(store) as (_server, base_url):
            # 1. POST /api/threads/<id>/challenge (action="comment") enqueues cio_challenge
            status, _hdrs, challenge_resp = _http_json(
                base_url,
                f"/api/threads/{tid}/challenge",
                method="POST",
                payload={
                    "action": "comment",
                    "body": challenge_text,
                    "author": "Murari (CIO)",
                },
            )
            assert status == 200
            assert challenge_resp["verdict"] == "CIO_COMMENT"
            assert challenge_resp["event_id"] is not None

            # 2. GET /api/threads/<id> exposes subscriptions + pending cio_challenge + live activity
            status, _hdrs, detail_before = _http_json(base_url, f"/api/threads/{tid}")
            assert status == 200
            assert len(detail_before["subscriptions"]) >= 4
            assert any(
                s["desk_id"] == "fundamental_balance_sheet" and s["role"] == "author"
                for s in detail_before["subscriptions"]
            )
            assert len(detail_before["events"]) == 1
            ev = detail_before["events"][0]
            assert ev["event_type"] == "cio_challenge"
            assert ev["status"] == "pending"
            assert ev["target_desk_id"] == "fundamental_balance_sheet"
            assert detail_before["deliberation_activity"] == {
                "label": "CIO challenge queued...",
                "pending_count": 1,
                "pending_desks": ["fundamental_balance_sheet"],
            }

            # 3. ThreadEventDispatcher drains cio_challenge -> author wakes & publishes Memo v2
            batch = dispatcher.process_pending_events(max_events=10, now=MARKET_OPEN_ET)
            assert batch.claimed == 1
            assert batch.completed == 1
            assert batch.failed == 0
            assert batch.desk_calls == 1
            assert batch.events[0].action == "revision_published"

            assert len(revision_prompts) == 1
            assert challenge_text in revision_prompts[0]

            # 4. GET /api/threads/<id> reflects Memo v2 + round-2 peer memo_posted activity
            status, _hdrs, detail_after = _http_json(base_url, f"/api/threads/{tid}")
            assert status == 200
            assert [r["version_num"] for r in detail_after["revisions"]] == [1, 2]
            assert detail_after["current_round"] == 2
            assert detail_after["deliberation_activity"]["label"] == "Waiting on peer desks..."
            assert detail_after["deliberation_activity"]["pending_count"] >= 3
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Strict Loop Guards & Multi-Round Configurability
# ---------------------------------------------------------------------------


def test_e2e_dedup_key_idempotency_prevents_duplicate_desk_runs(tmp_path: Path) -> None:
    """Re-enqueueing identical (thread_id, round_num, desk_id, event_type) events is a no-op."""
    store, _transport, runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_dedup.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=1),
        forbid_live_writes=True,
    )

    try:
        orig = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-dedup",
            emit_events=True,
        )
        tid = orig.threads[0].thread_id
        rev_id = orig.threads[0].revision_id

        initial_events = store.list_thread_events(tid, statuses=["pending"])
        peer_desks = [ev["target_desk_id"] for ev in initial_events]
        assert len(peer_desks) >= 3

        # Re-emit identical round-1 memo_posted events before draining -> must all be no-ops
        dup_ids = engine.emit_memo_posted_events(
            thread_id=tid,
            round_num=1,
            revision_id=rev_id,
            peer_desks=peer_desks,
        )
        assert dup_ids == []
        for ev in initial_events:
            again = store.enqueue_thread_event(
                thread_id=tid,
                event_type=ev["event_type"],
                target_desk_id=ev["target_desk_id"],
                round_num=ev["round_num"],
                payload=ev["payload"],
                dedup_key=ev["dedup_key"],
            )
            assert again is None

        assert len(store.list_thread_events(tid, statuses=["pending"])) == len(peer_desks)

        # Drain: each peer desk runs strictly once
        invocations_before = len(runner.invocations)
        batch = dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
        assert batch.claimed == len(peer_desks)
        assert batch.completed == len(peer_desks)
        assert batch.desk_calls == len(peer_desks)
        assert len(runner.invocations) - invocations_before == len(peer_desks)

        # Re-enqueueing the same dedup_keys AFTER completion is still a no-op
        for ev in initial_events:
            after_done = store.enqueue_thread_event(
                thread_id=tid,
                event_type=ev["event_type"],
                target_desk_id=ev["target_desk_id"],
                round_num=ev["round_num"],
                payload=ev["payload"],
                dedup_key=ev["dedup_key"],
            )
            assert after_done is None

        # Drain consensus_approved (after-hours), then confirm zero further desk calls
        dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
        idle = dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
        assert idle.claimed == 0
        assert idle.desk_calls == 0
        assert len(runner.invocations) - invocations_before == len(peer_desks)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("mode", "expected_cap"),
    [
        ("explicit", 3),
        ("env", 4),
    ],
)
def test_e2e_loop_cap_terminates_cleanly_with_killed_and_ic_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_cap: int,
) -> None:
    """Continuous REVISE feedback terminates at explicit max_rounds=3 or TRADING_COUNCIL_MAX_ROUNDS=4."""
    if mode == "env":
        monkeypatch.setenv(MAX_ROUNDS_ENV_VAR, str(expected_cap))
        assert resolve_max_rounds() == expected_cap
        engine_cap = None
        dispatcher_cap = None
    else:
        monkeypatch.delenv(MAX_ROUNDS_ENV_VAR, raising=False)
        engine_cap = expected_cap
        dispatcher_cap = expected_cap

    store, _transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        f"v31_e2e_cap_{mode}_{expected_cap}.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=None),
        forbid_live_writes=True,
        engine_max_rounds=engine_cap,
        dispatcher_max_rounds=dispatcher_cap,
    )

    try:
        assert engine.max_rounds == expected_cap
        assert dispatcher.max_rounds == expected_cap

        tid = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed=f"v31-cap-{mode}-{expected_cap}",
            emit_events=True,
        ).threads[0].thread_id

        # Drain event batches until queue empties (bounded guard prevents infinite loop)
        drains = 0
        for _ in range(expected_cap * 3 + 2):
            batch = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
            assert batch.failed == 0
            if batch.claimed == 0:
                break
            drains += 1

        assert drains >= expected_cap

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "KILLED"
        assert detail["current_round"] == expected_cap
        assert [r["version_num"] for r in detail["revisions"]] == list(range(1, expected_cap + 1))

        # Verify ic_memory lesson recorded for the killed thread
        memories = store.query_ic_memory(thread_id=tid)
        assert len(memories) >= 1
        assert memories[0]["thread_id"] == tid
        assert memories[0]["outcome"] == "KILLED"
        assert memories[0]["lessons"]

        # Zero pending / runaway events remain
        assert store.list_thread_events(tid, statuses=["pending"]) == []
        extra = dispatcher.process_pending_events(max_events=20, now=MARKET_OPEN_ET)
        assert extra.claimed == 0
        assert extra.desk_calls == 0
    finally:
        store.close()


def test_e2e_multi_round_support_beyond_v3_reaches_memo_v4_with_default_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default DEFAULT_MAX_ROUNDS=8 / MAX_VERSION_NUM=10 allows threads to reach Memo v4+ and approve."""
    monkeypatch.delenv(MAX_ROUNDS_ENV_VAR, raising=False)
    assert DEFAULT_MAX_ROUNDS == 8
    assert MAX_VERSION_NUM == 10
    assert resolve_max_rounds() == 8

    store, _transport, _runner, engine, dispatcher = _make_stack(
        tmp_path,
        "v31_e2e_memo_v4.db",
        handler=_build_multi_round_handler(symbol="NVDA", approve_on_version=4),
        forbid_live_writes=True,
    )

    try:
        assert engine.max_rounds == 8
        assert dispatcher.max_rounds == 8

        tid = engine.run_origination(
            {"equity": 2500.0, "watchlist": ["NVDA"]},
            desks=["fundamental_balance_sheet"],
            run_date="2026-12-30",
            seed="v31-memo-v4",
            emit_events=True,
        ).threads[0].thread_id

        # Rounds 1, 2, 3 -> REVISE -> Memo v2, v3, v4 -> Round 4 APPROVE -> CONSENSUS_APPROVED
        for _ in range(12):
            batch = dispatcher.process_pending_events(max_events=20, now=MARKET_CLOSED_ET)
            assert batch.failed == 0
            if batch.claimed == 0:
                break

        detail = store.get_thread_detail(tid)
        assert detail is not None
        assert detail["status"] == "CONSENSUS_APPROVED"
        assert detail["current_round"] == 4
        assert [r["version_num"] for r in detail["revisions"]] == [1, 2, 3, 4]
        assert detail["execution_audit"]["queued_for_market_open"] is True
        assert store.list_thread_events(tid, statuses=["pending"]) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Safety & Domain Isolation
# ---------------------------------------------------------------------------


def test_e2e_safety_zero_neuros_imports_in_src_and_fail_closed_policy() -> None:
    """AST scan confirms zero neuros imports in src/ and PolicyEngine remains strictly fail-closed."""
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
                        violations.append(
                            f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: import {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "neuros" or mod.startswith("neuros."):
                    violations.append(
                        f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: from {mod} import ..."
                    )
    assert violations == [], f"Domain isolation violated: {violations}"

    policy = PolicyEngine()
    clean_account = AccountState(
        equity_usd=2500.0,
        open_active_risk_usd=0.0,
        open_active_positions=0,
    )

    # 1. GOOGL / GOOG permanent ban
    googl_decision = policy.evaluate(
        OrderIntent(
            ticker="GOOGL",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=180.0,
            risk_usd=25.0,
            trade_date=date(2026, 12, 30),
        ),
        clean_account,
    )
    assert googl_decision.allowed is False
    assert any(
        "GOOGL" in str(v) or "ban" in str(v).lower()
        for v in googl_decision.violations
    )

    # 2. $400 active risk cap
    risk_cap_decision = policy.evaluate(
        OrderIntent(
            ticker="NVDA",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=125.0,
            risk_usd=50.0,
            trade_date=date(2026, 12, 30),
        ),
        AccountState(
            equity_usd=2500.0,
            open_active_risk_usd=360.0,
            open_active_positions=2,
        ),
    )
    assert risk_cap_decision.allowed is False

    # 3. Kill switch (equity <= $500 hard stop)
    kill_switch_decision = policy.evaluate(
        OrderIntent(
            ticker="NVDA",
            side="buy",
            sleeve="active",
            instrument="stock",
            notional_usd=125.0,
            risk_usd=20.0,
            trade_date=date(2026, 12, 30),
        ),
        AccountState(
            equity_usd=490.0,
            open_active_risk_usd=0.0,
            open_active_positions=0,
        ),
    )
    assert kill_switch_decision.allowed is False
