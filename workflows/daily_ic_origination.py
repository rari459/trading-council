"""Level-2 daily-ic-origination workflow (Trading Council v3 Stage 1).

Runs weekdays at 07:00 PT (before the 10:31 PT revision & auto-execution pass).

Flow:
  1. Deterministic step: load portfolio snapshot (from ``data.json`` or live
     Robinhood MCP sync).
  2. Stage 1 IC Origination: uses ``DeskRegistry``, ``ProviderPoolRouter``,
     ``ResearchToolkit``, ``InvestmentCommitteeEngine``, and ``CouncilStore``
     to originate Memo v1 research threads across core desks (and select
     relevant specialist desks).
     When ``NEUROS_OFFLINE=1`` is set and no explicit ``ic_engine`` /
     ``router`` / ``runner`` is injected, completes deterministically in
     offline mode without invoking external AI CLIs or network MCP.
  3. Artifact: persist the origination summary record.

Domain logic lives in ``src/`` — zero ``neuros`` imports there.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any, Sequence

from src.connectors.portfolio_sync import load_portfolio_snapshot
from workflows._neuros_compat import neuros
from workflows.daily_council_pass import resolve_db_url

_OFFLINE_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _is_offline_env() -> bool:
    return os.environ.get("NEUROS_OFFLINE", "").strip().lower() in _OFFLINE_TRUTHY


def _load_portfolio(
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


def _run_stage1_origination(
    *,
    resolved_date: str,
    positions_data: dict[str, Any],
    symbols: Sequence[str] | None = None,
    desks: Sequence[Any] | None = None,
    live_sync: bool = False,
    db_url: str | None = None,
    connector: Any | None = None,
    store: Any | None = None,
    desk_registry: Any | None = None,
    router: Any | None = None,
    runner: Any | None = None,
    research_toolkit: Any | None = None,
    ic_engine: Any | None = None,
    session_id: str | None = None,
    seed: int | str | None = None,
    ic_memory_limit: int = 20,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Wire v3 desks, router, toolkit, store, and InvestmentCommitteeEngine for Stage 1."""
    from src.connectors.robinhood_mcp import RobinhoodMCPConnector
    from src.council_store import CouncilStore
    from src.deliberation.ic_engine import InvestmentCommitteeEngine
    from src.deliberation.providers import CLIProviderRunner
    from src.desks.registry import DeskRegistry
    from src.desks.router import ProviderPoolRouter
    from src.research.toolkit import ResearchToolkit

    sync_meta = positions_data.get("sync_meta") or {
        "source": "data.json",
        "live_synced": False,
        "error": None,
    }

    # In offline mode without injected runtime collaborators, avoid external
    # CLI / MCP calls while still returning a structured origination payload.
    if (
        _is_offline_env()
        and ic_engine is None
        and router is None
        and runner is None
    ):
        ic_memory_count = 0
        if store is not None and hasattr(store, "query_ic_memory"):
            ic_memory_count = len(store.query_ic_memory(limit=ic_memory_limit))
        return {
            "date": resolved_date,
            "mode": "offline",
            "threads": [],
            "thread_ids": [],
            "failed_desks": [],
            "ic_memory_count": ic_memory_count,
            "positions_reviewed": len(positions_data.get("positions", [])),
            "live_synced": bool(sync_meta.get("live_synced", False)),
            "sync_meta": sync_meta,
            "summary": (
                f"Daily IC origination {resolved_date} (offline): "
                f"0 thread(s) originated, {ic_memory_count} IC memory item(s) available."
            ),
        }

    owns_store = False
    active_store = store
    if active_store is None:
        if ic_engine is not None and getattr(ic_engine, "store", None) is not None:
            active_store = ic_engine.store
        else:
            active_store = CouncilStore(dsn=resolve_db_url(db_url))
            active_store.init_schema()
            owns_store = True

    try:
        if ic_engine is not None:
            active_engine = ic_engine
        else:
            active_registry = desk_registry or DeskRegistry()
            active_router = router or ProviderPoolRouter(
                runner=runner or CLIProviderRunner(),
                registry=active_registry,
            )
            if research_toolkit is not None:
                active_toolkit = research_toolkit
            else:
                active_connector = connector or RobinhoodMCPConnector(
                    live_writes_enabled=False
                )
                active_toolkit = ResearchToolkit(connector=active_connector)
            active_engine = InvestmentCommitteeEngine(
                desk_registry=active_registry,
                router=active_router,
                research_toolkit=active_toolkit,
                store=active_store,
            )

        origination = active_engine.run_origination(
            positions_data,
            symbols=symbols,
            desks=desks,
            session_id=session_id,
            run_date=resolved_date,
            seed=seed,
            ic_memory_limit=ic_memory_limit,
            timeout_seconds=timeout_seconds,
        )

        thread_ids = [t.thread_id for t in origination.threads]
        summary = (
            f"Daily IC origination {resolved_date}: "
            f"{len(origination.threads)} thread(s) originated, "
            f"{len(origination.failed_desks)} desk failure(s), "
            f"{origination.ic_memory_count} IC memory item(s) loaded."
        )
        return {
            "date": resolved_date,
            "mode": "v3_ic",
            "threads": [t.to_dict() for t in origination.threads],
            "thread_ids": thread_ids,
            "failed_desks": [d.to_dict() for d in origination.failed_desks],
            "ic_memory_count": origination.ic_memory_count,
            "positions_reviewed": len(positions_data.get("positions", [])),
            "live_synced": bool(sync_meta.get("live_synced", False)),
            "sync_meta": sync_meta,
            "summary": summary,
        }
    finally:
        if owns_store:
            active_store.close()


@neuros.workflow(
    name="daily-ic-origination",
    project="trading-council",
    token_budget=50_000,
)
def run_daily_ic_origination(
    run_date: str | None = None,
    data_json_path: str = "data.json",
    *,
    symbols: Sequence[str] | None = None,
    desks: Sequence[Any] | None = None,
    live_sync: bool = False,
    db_url: str | None = None,
    connector: Any | None = None,
    store: Any | None = None,
    desk_registry: Any | None = None,
    router: Any | None = None,
    runner: Any | None = None,
    research_toolkit: Any | None = None,
    ic_engine: Any | None = None,
    session_id: str | None = None,
    seed: int | str | None = None,
    ic_memory_limit: int = 20,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Weekday 07:00 PT Stage 1 Daily IC Origination workflow."""
    resolved_date = run_date or date.today().isoformat()

    if live_sync or connector is not None:
        positions_data: dict[str, Any] = neuros.step(
            "load-portfolio-snapshot",
            fn=lambda: _load_portfolio(
                data_json_path,
                live_sync=live_sync,
                connector=connector,
            ),
            args=[],
        )
    else:
        positions_data = neuros.step(
            "load-portfolio-snapshot",
            fn=_load_portfolio,
            args=[data_json_path],
        )

    origination_payload: dict[str, Any] = neuros.step(
        "run-ic-origination",
        fn=lambda: _run_stage1_origination(
            resolved_date=resolved_date,
            positions_data=positions_data,
            symbols=symbols,
            desks=desks,
            live_sync=live_sync,
            db_url=db_url,
            connector=connector,
            store=store,
            desk_registry=desk_registry,
            router=router,
            runner=runner,
            research_toolkit=research_toolkit,
            ic_engine=ic_engine,
            session_id=session_id,
            seed=seed,
            ic_memory_limit=ic_memory_limit,
            timeout_seconds=timeout_seconds,
        ),
        args=[],
    )

    metadata: dict[str, Any] = {
        "date": resolved_date,
        "mode": origination_payload["mode"],
        "thread_count": len(origination_payload["threads"]),
        "failed_desk_count": len(origination_payload["failed_desks"]),
        "ic_memory_count": origination_payload["ic_memory_count"],
        "live_synced": origination_payload["live_synced"],
    }

    rec = neuros.artifact(
        "daily-ic-origination",
        kind="ic-origination",
        content=origination_payload,
        metadata=metadata,
    )
    return rec
