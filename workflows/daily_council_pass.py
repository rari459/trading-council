"""Level-2 daily-council-pass workflow.

Runs weekdays at 10:31 PT.

Flow:
  1. Deterministic step: load positions (from data.json or live Robinhood MCP sync).
  2. Deterministic step: policy check against hard limits.
  3. Either:
     - Offline deterministic stub (default when ``deliberate=False`` and no
       ``engine`` is supplied): cached agent draft (0-token skip on unchanged input).
     - Live 3-round deliberation (when ``deliberate=True`` or ``engine`` is
       supplied): runs ``DeliberationEngine`` (gemini/codex/claude), persists
       session/proposals/critiques/votes/policy verdicts to ``CouncilStore``,
       and executes consensus+policy-approved orders through
       ``RobinhoodMCPConnector`` (dry-run by default; live writes require
       explicit ``execute_live=True``).
  4. Artifact: persist the signed pass record.

Domain logic lives in src/ — no neuros imports there.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from src.connectors.portfolio_sync import (
    build_account_state_from_snapshot,
    load_portfolio_snapshot,
    proposal_to_order_params,
)
from workflows._neuros_compat import neuros
from workflows._position_helpers import total_active_risk_usd

DEFAULT_SQLITE_DB_URL = "sqlite:///journal/council.db"


def resolve_db_url(db_url: str | None = None) -> str:
    """Resolve CouncilStore DSN from explicit arg, env vars, or SQLite fallback."""
    candidates = (
        db_url,
        os.environ.get("NEUROS_DBOS_URL"),
        os.environ.get("DATABASE_URL"),
        os.environ.get("COUNCIL_DATABASE_URL"),
    )
    for candidate in candidates:
        if isinstance(candidate, str):
            cleaned = candidate.strip()
            if cleaned:
                return cleaned
    return DEFAULT_SQLITE_DB_URL


def _load_positions(
    data_json_path: str,
    live_sync: bool = False,
    connector: Any | None = None,
) -> dict[str, Any]:
    snapshot = load_portfolio_snapshot(
        data_json_path,
        live_sync=live_sync,
        connector=connector,
    )
    return {
        "positions": snapshot.get("positions", []),
        "account": snapshot.get("account", {}),
        "strategies": snapshot.get("strategies", []),
        "sync_meta": snapshot.get(
            "sync_meta",
            {"source": "data.json", "live_synced": False, "error": None},
        ),
    }


def _policy_check(positions_data: dict[str, Any]) -> dict[str, Any]:
    from src.policy import (
        BANNED_TICKERS,
        KILL_SWITCH_HALF_SIZE_USD,
        KILL_SWITCH_STOP_TRADING_USD,
        MAX_ACCOUNT_ACTIVE_RISK_USD,
        MIN_LONG_OPTION_DTE,
    )

    positions = positions_data.get("positions", [])
    account = positions_data.get("account", {})
    equity = float(account.get("equity", 9999))

    total_active_risk = total_active_risk_usd(positions)

    flags = []
    if total_active_risk > MAX_ACCOUNT_ACTIVE_RISK_USD:
        flags.append(f"active_risk_breach: ${total_active_risk:.2f} > ${MAX_ACCOUNT_ACTIVE_RISK_USD}")
    if equity <= KILL_SWITCH_STOP_TRADING_USD:
        flags.append(f"kill_switch_stop: equity ${equity:.2f}")
    elif equity <= KILL_SWITCH_HALF_SIZE_USD:
        flags.append(f"kill_switch_half: equity ${equity:.2f}")

    for p in positions:
        ticker = str(p.get("ticker", "")).upper()
        if ticker in BANNED_TICKERS:
            flags.append(f"banned_ticker: {ticker}")
        dte = p.get("dte")
        if dte is not None and float(dte) < MIN_LONG_OPTION_DTE:
            if str(p.get("instrument_type", "")).lower() in ("long_option",):
                flags.append(f"dte_breach: {ticker} has {dte} DTE < {MIN_LONG_OPTION_DTE}")

    return {
        "flags": flags,
        "total_active_risk_usd": total_active_risk,
        "equity": equity,
        "position_count": len(positions),
    }


def _draft_council_pass(
    policy_check: dict[str, Any],
    positions_data: dict[str, Any],
    run_date: str,
) -> tuple[dict[str, Any], int]:
    """Deterministic offline council-pass summary (used when deliberation is disabled)."""
    flags = policy_check.get("flags", [])
    positions = positions_data.get("positions", [])
    summary_lines = [
        f"Daily council pass {run_date}.",
        f"Positions: {len(positions)}. Active risk: ${policy_check['total_active_risk_usd']:.2f}.",
    ]
    if flags:
        summary_lines.append(f"Policy flags: {'; '.join(flags)}")
    else:
        summary_lines.append("No policy flags.")
    output = {
        "date": run_date,
        "summary": " ".join(summary_lines),
        "flags": flags,
        "positions_reviewed": len(positions),
        "action_items": [],
    }
    # ~1 token per 4 chars: stable deterministic stub
    tokens = sum(len(str(v)) for v in output.values()) // 4
    return (output, tokens)


def _run_deliberation_pass(
    *,
    resolved_date: str,
    positions_data: dict[str, Any],
    policy_result: dict[str, Any],
    execute_live: bool = False,
    live_sync: bool = False,
    db_url: str | None = None,
    connector: Any | None = None,
    store: Any | None = None,
    engine: Any | None = None,
    providers: Any | None = None,
    trigger_source: str = "daily-council-pass",
) -> dict[str, Any]:
    """Run 3-round DeliberationEngine, persist to CouncilStore, and execute approved orders."""
    from src.connectors.robinhood_mcp import RobinhoodMCPConnector
    from src.council_store import CouncilStore
    from src.deliberation.engine import DeliberationEngine, _advance_account_state
    from src.deliberation.providers import CLIProviderRunner

    dry_run = not bool(execute_live)
    owns_store = False
    active_store = store
    if active_store is None:
        if engine is not None and getattr(engine, "store", None) is not None:
            active_store = engine.store
        else:
            active_store = CouncilStore(dsn=resolve_db_url(db_url))
            active_store.init_schema()
            owns_store = True

    try:
        active_engine = engine or DeliberationEngine(
            providers=providers or CLIProviderRunner(),
            store=active_store,
        )

        account_state = build_account_state_from_snapshot(
            positions_data,
            connector=connector if live_sync else None,
        )

        session_result = active_engine.run_session(
            positions_data,
            account_state,
            run_date=resolved_date,
            trigger_source=trigger_source,
        )

        active_connector = connector
        if active_connector is None and (live_sync or execute_live):
            active_connector = RobinhoodMCPConnector(live_writes_enabled=bool(execute_live))

        executions: list[dict[str, Any]] = []
        action_items: list[dict[str, Any]] = []
        running_account = account_state

        for outcome in session_result.approved_outcomes:
            if outcome.order_intent is None:
                continue

            if active_connector is not None:
                order_params = proposal_to_order_params(outcome.proposal)
                exec_res = active_connector.execute_order(
                    outcome.order_intent,
                    running_account,
                    order_params,
                    dry_run=dry_run,
                )
                record_id = active_store.save_execution_record(
                    session_result.session_id,
                    outcome.proposal_id,
                    outcome.proposal.ticker,
                    outcome.proposal.side,
                    dry_run=exec_res.dry_run,
                    status=exec_res.status,
                    review_payload=exec_res.review_response,
                    place_payload=exec_res.place_response,
                    error_message=exec_res.error,
                )
                exec_entry = {
                    "record_id": record_id,
                    "proposal_id": outcome.proposal_id,
                    "ticker": outcome.proposal.ticker,
                    "side": outcome.proposal.side,
                    "allowed": exec_res.allowed,
                    "status": exec_res.status,
                    "dry_run": exec_res.dry_run,
                    "error": exec_res.error,
                }
                if exec_res.allowed and not outcome.order_intent.is_closing:
                    running_account = _advance_account_state(
                        running_account,
                        outcome.order_intent,
                    )
            else:
                record_id = active_store.save_execution_record(
                    session_result.session_id,
                    outcome.proposal_id,
                    outcome.proposal.ticker,
                    outcome.proposal.side,
                    dry_run=True,
                    status="dry_run_no_connector",
                    error_message=None,
                )
                exec_entry = {
                    "record_id": record_id,
                    "proposal_id": outcome.proposal_id,
                    "ticker": outcome.proposal.ticker,
                    "side": outcome.proposal.side,
                    "allowed": True,
                    "status": "dry_run_no_connector",
                    "dry_run": True,
                    "error": None,
                }

            executions.append(exec_entry)
            action_items.append(
                {
                    "proposal_id": outcome.proposal_id,
                    "ticker": outcome.proposal.ticker,
                    "side": outcome.proposal.side,
                    "notional_usd": outcome.proposal.notional_usd,
                    "status": exec_entry["status"],
                    "dry_run": exec_entry["dry_run"],
                }
            )

        sync_meta = positions_data.get("sync_meta") or {
            "source": "data.json",
            "live_synced": False,
            "error": None,
        }
        return {
            "date": resolved_date,
            "summary": session_result.summary,
            "flags": policy_result.get("flags", []),
            "positions_reviewed": len(positions_data.get("positions", [])),
            "action_items": action_items,
            "session_id": session_result.session_id,
            "deliberation": session_result.to_dict(),
            "executions": executions,
            "dry_run": dry_run,
            "live_synced": bool(sync_meta.get("live_synced", False)),
            "sync_meta": sync_meta,
        }
    finally:
        if owns_store:
            active_store.close()


def _has_active_v3_threads(store: Any | None) -> bool:
    """Return True if store contains any OPEN, IN_REVISION, or CONSENSUS_APPROVED v3 threads."""
    if store is None or not hasattr(store, "list_threads"):
        return False
    for status in ("OPEN", "IN_REVISION", "CONSENSUS_APPROVED"):
        try:
            if store.list_threads(status=status, limit=1):
                return True
        except Exception:
            return False
    return False


def _run_v3_ic_execution_pass(
    *,
    resolved_date: str,
    positions_data: dict[str, Any],
    policy_result: dict[str, Any],
    live_sync: bool = False,
    db_url: str | None = None,
    connector: Any | None = None,
    store: Any | None = None,
    ic_engine: Any | None = None,
    auto_executor: Any | None = None,
) -> dict[str, Any]:
    """Run v3 IC revision loop (for open/in-revision threads) + fail-closed auto-execution."""
    from src.connectors.robinhood_mcp import RobinhoodMCPConnector
    from src.council_store import CouncilStore
    from src.execution.auto_executor import AutoExecutionPipeline, is_live_execution_enabled

    owns_store = False
    active_store = store
    if active_store is None:
        if auto_executor is not None and getattr(auto_executor, "store", None) is not None:
            active_store = auto_executor.store
        elif ic_engine is not None and getattr(ic_engine, "store", None) is not None:
            active_store = ic_engine.store
        else:
            active_store = CouncilStore(dsn=resolve_db_url(db_url))
            active_store.init_schema()
            owns_store = True

    try:
        # 1. Advance OPEN / IN_REVISION threads when an IC engine is supplied
        v3_revisions: list[dict[str, Any]] = []
        if ic_engine is not None:
            pending_threads = (
                active_store.list_threads(status="OPEN", limit=50)
                + active_store.list_threads(status="IN_REVISION", limit=50)
            )
            seen_ids: set[str] = set()
            for thread in pending_threads:
                tid = thread["thread_id"]
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                rounds = ic_engine.run_revision_loop(tid, run_date=resolved_date)
                final_detail = active_store.get_thread_detail(tid)
                v3_revisions.append(
                    {
                        "thread_id": tid,
                        "rounds_run": len(rounds),
                        "final_status": (
                            final_detail["status"] if final_detail else thread["status"]
                        ),
                    }
                )

        # 2. Fail-closed auto-execution for CONSENSUS_APPROVED threads
        live_env_enabled = is_live_execution_enabled()
        active_connector = connector
        if active_connector is None and auto_executor is None and (live_sync or live_env_enabled):
            active_connector = RobinhoodMCPConnector(live_writes_enabled=live_env_enabled)

        pipeline = auto_executor or AutoExecutionPipeline(
            store=active_store,
            connector=active_connector,
        )

        account_state = build_account_state_from_snapshot(
            positions_data,
            connector=active_connector if live_sync else None,
        )

        raw_account = positions_data.get("account")
        live_synced = bool(
            (positions_data.get("sync_meta") or {}).get("live_synced", False)
        )
        account_snapshot: dict[str, Any] | None = None
        if isinstance(raw_account, dict) and (live_synced or pipeline.connector is None):
            account_snapshot = dict(raw_account)

        try:
            trade_date = date.fromisoformat(resolved_date)
        except ValueError:
            trade_date = date.today()

        outcomes = pipeline.execute_approved_threads(
            account_state,
            account_snapshot=account_snapshot,
            trade_date=trade_date,
        )

        v3_executions = [o.to_dict() for o in outcomes]
        action_items = [
            {
                "thread_id": o.thread_id,
                "symbol": o.symbol,
                "memo_kind": o.memo_kind,
                "status": o.status,
                "thread_status": o.thread_status,
                "dry_run": o.dry_run,
            }
            for o in outcomes
        ]
        dry_run = not pipeline.live_execution_enabled
        sync_meta = positions_data.get("sync_meta") or {
            "source": "data.json",
            "live_synced": False,
            "error": None,
        }
        executed_count = sum(1 for o in outcomes if o.thread_status == "EXECUTED")
        summary = (
            f"Daily council pass {resolved_date} (v3 IC): "
            f"{len(v3_revisions)} thread(s) revised, "
            f"{len(outcomes)} approved thread(s) evaluated, "
            f"{executed_count} executed (dry_run={dry_run})."
        )
        return {
            "date": resolved_date,
            "summary": summary,
            "flags": policy_result.get("flags", []),
            "positions_reviewed": len(positions_data.get("positions", [])),
            "action_items": action_items,
            "v3_revisions": v3_revisions,
            "v3_executions": v3_executions,
            "dry_run": dry_run,
            "live_synced": bool(sync_meta.get("live_synced", False)),
            "sync_meta": sync_meta,
        }
    finally:
        if owns_store:
            active_store.close()


_PASS_SCHEMA = {
    "type": "object",
    "required": ["date", "summary", "flags", "positions_reviewed", "action_items"],
    "properties": {
        "date": {"type": "string"},
        "summary": {"type": "string", "minLength": 1},
        "flags": {"type": "array"},
        "positions_reviewed": {"type": "integer"},
        "action_items": {"type": "array"},
    },
}


@neuros.workflow(name="daily-council-pass", project="trading-council", token_budget=50_000)
def run_daily_council_pass(
    run_date: str | None = None,
    data_json_path: str = "data.json",
    *,
    deliberate: bool = False,
    live_sync: bool = False,
    execute_live: bool = False,
    db_url: str | None = None,
    connector: Any | None = None,
    store: Any | None = None,
    engine: Any | None = None,
    providers: Any | None = None,
    trigger_source: str = "daily-council-pass",
    v3_mode: bool = False,
    ic_engine: Any | None = None,
    auto_executor: Any | None = None,
) -> dict[str, Any]:
    """Weekday 10:31 PT council pass.

    Backward-compatible offline mode (``deliberate=False``, ``engine=None``):
    deterministic checks -> cached agent draft -> artifact (0-token skip on
    unchanged inputs).

    v2 deliberation mode (``deliberate=True`` or ``engine`` provided):
    optional live Robinhood MCP sync -> deterministic policy check ->
    3-round ``DeliberationEngine`` -> ``CouncilStore`` persistence ->
    dry-run (default) or opt-in live ``RobinhoodMCPConnector`` execution.

    v3 IC revision + auto-execution mode (``v3_mode=True``, ``ic_engine`` /
    ``auto_executor`` provided, or active v3 threads present in ``store``):
    advances open/in-revision IC threads and runs fail-closed
    ``AutoExecutionPipeline`` on ``CONSENSUS_APPROVED`` threads.
    """
    resolved_date = run_date or date.today().isoformat()

    if live_sync or connector is not None:
        positions_data: dict = neuros.step(
            "load-positions",
            fn=lambda: _load_positions(
                data_json_path,
                live_sync=live_sync,
                connector=connector,
            ),
            args=[],
        )
    else:
        positions_data = neuros.step(
            "load-positions",
            fn=_load_positions,
            args=[data_json_path],
        )

    policy_result: dict = neuros.step(
        "policy-check",
        fn=_policy_check,
        args=[positions_data],
    )

    run_v3 = bool(
        v3_mode
        or ic_engine is not None
        or auto_executor is not None
        or _has_active_v3_threads(store)
    )

    if deliberate or engine is not None:
        draft: dict = neuros.step(
            "run-deliberation",
            fn=lambda: _run_deliberation_pass(
                resolved_date=resolved_date,
                positions_data=positions_data,
                policy_result=policy_result,
                execute_live=execute_live,
                live_sync=live_sync,
                db_url=db_url,
                connector=connector,
                store=store,
                engine=engine,
                providers=providers,
                trigger_source=trigger_source,
            ),
            args=[],
        )
        metadata = {
            "date": resolved_date,
            "session_id": draft["session_id"],
            "deliberated": True,
            "dry_run": draft["dry_run"],
            "live_synced": draft["live_synced"],
        }
        if run_v3:
            v3_result: dict = neuros.step(
                "run-v3-ic-execution",
                fn=lambda: _run_v3_ic_execution_pass(
                    resolved_date=resolved_date,
                    positions_data=positions_data,
                    policy_result=policy_result,
                    live_sync=live_sync,
                    db_url=db_url,
                    connector=connector,
                    store=store,
                    ic_engine=ic_engine,
                    auto_executor=auto_executor,
                ),
                args=[],
            )
            draft["v3_ic"] = v3_result
            draft["action_items"] = list(draft.get("action_items") or []) + list(
                v3_result.get("action_items") or []
            )
            metadata["v3_ic"] = True
    elif run_v3:
        draft = neuros.step(
            "run-v3-ic-execution",
            fn=lambda: _run_v3_ic_execution_pass(
                resolved_date=resolved_date,
                positions_data=positions_data,
                policy_result=policy_result,
                live_sync=live_sync,
                db_url=db_url,
                connector=connector,
                store=store,
                ic_engine=ic_engine,
                auto_executor=auto_executor,
            ),
            args=[],
        )
        metadata = {
            "date": resolved_date,
            "v3_ic": True,
            "dry_run": draft["dry_run"],
            "live_synced": draft["live_synced"],
        }
    else:
        draft = neuros.agent(
            "draft-council-pass",
            fn=_draft_council_pass,
            inputs={
                "policy_check": policy_result,
                "positions_data": positions_data,
                "run_date": resolved_date,
            },
            schema=_PASS_SCHEMA,
        )
        metadata = {"date": resolved_date}

    rec = neuros.artifact(
        "daily-council-pass",
        kind="council-pass",
        content=draft,
        metadata=metadata,
    )
    return rec
