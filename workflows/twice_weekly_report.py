"""Level-2 twice-weekly-report workflow.

Runs Mon/Thu at 05:52 PT.

Flow:
  1. Deterministic step: optional live portfolio sync + score strategies from fills (src/scorer.py).
  2. bounded_review_loop: producer drafts the report, reviewer checks it.
     Both agent steps benefit from SHA-256 input-hash caching (0-token skip).
  3. Artifact: persist the reviewed report.

Domain logic lives in src/scorer.py — no neuros imports there.
"""

from __future__ import annotations

import csv
import os
from datetime import date
from typing import Any

from capabilities import bounded_review_loop
from src.connectors.portfolio_sync import load_portfolio_snapshot
from src.scorer import StrategyScorer, _extract_pnl_from_note
from workflows._neuros_compat import neuros


def _score_strategies(
    fills_csv_path: str,
    data_json_path: str,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scorer = StrategyScorer()
    if snapshot is not None:
        with open(fills_csv_path, "r", encoding="utf-8", newline="") as f:
            fills = list(csv.DictReader(f))
        statuses: dict[str, str] = {}
        for s in snapshot.get("strategies", []):
            sid = str(s.get("id", "")).strip()
            if sid:
                statuses[sid] = str(s.get("status", "Unknown")).strip()
        scores = scorer.score_fills(fills, strategy_statuses=statuses)
    else:
        scores = scorer.score_from_files(fills_csv_path, data_json_path)

    return {
        strategy_id: {
            "status": s.status,
            "sample_size": s.sample_size,
            "wins": s.wins,
            "losses": s.losses,
            "win_rate": s.win_rate,
            "avg_win": s.avg_win,
            "avg_loss": s.avg_loss,
            "total_pnl": s.total_pnl,
            "expectancy": s.expectancy,
            "decision": s.decision.value if s.decision else None,
        }
        for strategy_id, s in scores.items()
    }


def _produce_report(
    scores: dict[str, Any],
    run_date: str,
    round: int,
    feedback: str | None,
) -> tuple[dict[str, Any], int]:
    """Stub producer — replace with real model call in production."""
    strategies_summary = []
    for sid, s in scores.items():
        strategies_summary.append(
            f"{sid} ({s.get('status', 'Unknown')}): {s['sample_size']} trades, "
            f"win_rate={s['win_rate']:.1%}, expectancy=${s['expectancy']:.2f}, "
            f"decision={s['decision']}"
        )
    report = {
        "date": run_date,
        "round": round,
        "strategies": scores,
        "narrative": (
            f"Twice-weekly strategy report for {run_date} (round {round}). "
            + (f"Revision note: {feedback}. " if feedback else "")
            + f"Scored {len(scores)} strategies. "
            + ("; ".join(strategies_summary) or "No strategy fills found.")
        ),
        "feedback_applied": feedback,
    }
    tokens = len(str(report)) // 4
    return (report, tokens)


def _review_report(
    scores: dict[str, Any],
    round: int,
    draft: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Stub reviewer — replace with real model call in production."""
    issues = []
    if not draft.get("narrative"):
        issues.append("missing narrative")
    if not draft.get("strategies"):
        issues.append("no strategy data")
    approved = len(issues) == 0
    tokens = 50
    return (
        {"approved": approved, "feedback": "; ".join(issues) if issues else "looks good"},
        tokens,
    )


_REPORT_SCHEMA = {
    "type": "object",
    "required": ["date", "round", "strategies", "narrative"],
    "properties": {
        "date": {"type": "string"},
        "round": {"type": "integer"},
        "strategies": {"type": "object"},
        "narrative": {"type": "string", "minLength": 1},
        "feedback_applied": {},
    },
}


def _resolve_optional_db_url(db_url: str | None = None) -> str | None:
    """Resolve an explicit or environment-configured CouncilStore DSN (no default file)."""
    for candidate in (
        db_url,
        os.environ.get("COUNCIL_DATABASE_URL"),
        os.environ.get("NEUROS_DBOS_URL"),
        os.environ.get("DATABASE_URL"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _update_ic_memory_post_mortem(
    *,
    resolved_date: str,
    fills_csv_path: str,
    scores: dict[str, Any],
    store: Any | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Append closed-trade and killed-thread post-mortem lessons into ``ic_memory``."""
    from src.council_store import CouncilStore

    owns_store = False
    active_store = store
    if active_store is None:
        resolved_dsn = _resolve_optional_db_url(db_url)
        if not resolved_dsn:
            return {
                "enabled": False,
                "saved_count": 0,
                "closed_trades_saved": 0,
                "killed_threads_saved": 0,
                "skipped_duplicates": 0,
                "memory_ids": [],
            }
        active_store = CouncilStore(dsn=resolved_dsn)
        active_store.init_schema()
        owns_store = True

    memory_ids: list[str] = []
    closed_trades_saved = 0
    killed_threads_saved = 0
    skipped_duplicates = 0

    try:
        # 1. Closed trades from fills.csv (exits with explicit realized P&L)
        if os.path.exists(fills_csv_path):
            with open(fills_csv_path, "r", encoding="utf-8", newline="") as f:
                fills = list(csv.DictReader(f))
        else:
            fills = []

        for row in fills:
            note = str(row.get("note") or "").strip()
            pnl = _extract_pnl_from_note(note)
            if pnl is None:
                continue
            strategy = str(row.get("strategy") or "").strip()
            if strategy.lower() == "cash parking":
                continue
            ticker = str(row.get("ticker") or "").strip().upper() or None
            fill_date = str(row.get("date") or resolved_date).strip()
            outcome = "WIN" if pnl >= 0 else "LOSS"
            dedupe_tag = f"fill:{fill_date}:{ticker or 'UNKNOWN'}:{strategy or 'NONE'}:{pnl:.2f}"
            if active_store.query_ic_memory(tag=dedupe_tag, limit=1):
                skipped_duplicates += 1
                continue

            score_info = scores.get(strategy) if strategy else None
            lessons: list[str] = []
            if note:
                lessons.append(note)
            if isinstance(score_info, dict):
                lessons.append(
                    f"Strategy {strategy} standing as of {resolved_date}: "
                    f"win_rate={score_info['win_rate']:.1%}, "
                    f"expectancy=${score_info['expectancy']:.2f}, "
                    f"decision={score_info['decision']}."
                )
            if not lessons:
                lessons.append(f"Closed {ticker or 'position'} with P&L {pnl:+.2f}.")

            summary = (
                f"Closed-trade post-mortem ({fill_date}): {ticker or 'UNKNOWN'} "
                f"[{strategy or 'unassigned'}] realized P&L {pnl:+.2f} ({outcome})."
            )
            tags = [
                "post_mortem",
                "closed_trade",
                outcome.lower(),
                dedupe_tag,
            ]
            if strategy:
                tags.append(strategy.lower())

            mid = active_store.save_ic_memory(
                outcome=outcome,
                summary=summary,
                symbol=ticker,
                strategy_name=strategy or None,
                pnl_usd=pnl,
                lessons=lessons,
                tags=tags,
            )
            memory_ids.append(mid)
            closed_trades_saved += 1

        # 2. Killed v3 IC research threads persisted in CouncilStore
        killed_threads = (
            active_store.list_threads(status="KILLED", limit=50)
            if hasattr(active_store, "list_threads")
            else []
        )
        for thread in killed_threads:
            tid = thread["thread_id"]
            if active_store.query_ic_memory(thread_id=tid, tag="post_mortem", limit=1):
                skipped_duplicates += 1
                continue

            detail = (
                active_store.get_thread_detail(tid)
                if hasattr(active_store, "get_thread_detail")
                else None
            )
            replies = (detail or {}).get("replies") or []
            lessons_list: list[str] = []
            seen_lessons: set[str] = set()
            for rep in replies:
                if rep.get("verdict") not in ("REJECT", "REVISE"):
                    continue
                for gap in rep.get("gaps") or []:
                    cleaned = str(gap).strip()
                    if cleaned and cleaned not in seen_lessons:
                        seen_lessons.add(cleaned)
                        lessons_list.append(cleaned)
                rationale = str(rep.get("rationale") or "").strip()
                if rationale and rationale not in seen_lessons:
                    seen_lessons.add(rationale)
                    lessons_list.append(rationale)
            if not lessons_list:
                lessons_list.append(
                    f"Thread {thread['title']!r} killed at round {thread['current_round']} without IC consensus."
                )

            summary = (
                f"Killed-thread post-mortem ({resolved_date}): {thread['title']!r} "
                f"({thread['originating_desk']}, round {thread['current_round']})."
            )
            strategy_name = (
                thread["title"] if thread.get("memo_kind") == "strategy" else None
            )
            tags = [
                "post_mortem",
                "killed_thread",
                str(thread["originating_desk"]),
                f"thread:{tid}",
            ]
            mid = active_store.save_ic_memory(
                outcome="KILLED",
                summary=summary,
                thread_id=tid,
                symbol=thread.get("symbol"),
                strategy_name=strategy_name,
                lessons=lessons_list,
                tags=tags,
            )
            memory_ids.append(mid)
            killed_threads_saved += 1

        return {
            "enabled": True,
            "saved_count": len(memory_ids),
            "closed_trades_saved": closed_trades_saved,
            "killed_threads_saved": killed_threads_saved,
            "skipped_duplicates": skipped_duplicates,
            "memory_ids": memory_ids,
        }
    finally:
        if owns_store:
            active_store.close()


@neuros.workflow(name="twice-weekly-report", project="trading-council", token_budget=50_000)
def run_twice_weekly_report(
    run_date: str | None = None,
    fills_csv_path: str = "journal/fills.csv",
    data_json_path: str = "data.json",
    *,
    live_sync: bool = False,
    connector: Any | None = None,
    store: Any | None = None,
    db_url: str | None = None,
    update_ic_memory: bool = True,
) -> dict[str, Any]:
    """Mon/Thu 05:52 PT: scorer -> agent draft -> bounded_review_loop -> ic_memory post-mortem -> artifact."""
    resolved_date = run_date or date.today().isoformat()

    snapshot: dict[str, Any] | None = None
    sync_meta: dict[str, Any] = {
        "source": "data.json",
        "live_synced": False,
        "error": None,
    }
    if live_sync:
        snapshot = neuros.step(
            "sync-portfolio",
            fn=lambda: load_portfolio_snapshot(
                data_json_path,
                live_sync=True,
                connector=connector,
            ),
            args=[],
        )
        sync_meta = snapshot.get("sync_meta", sync_meta)

    scores: dict = neuros.step(
        "score-strategies",
        fn=_score_strategies,
        args=[fills_csv_path, data_json_path, snapshot]
        if snapshot is not None
        else [fills_csv_path, data_json_path],
    )

    loop_result: dict = bounded_review_loop(
        "twice-weekly-report",
        producer_fn=_produce_report,
        reviewer_fn=_review_report,
        producer_inputs={"scores": scores, "run_date": resolved_date},
        reviewer_inputs={"scores": scores},
        producer_schema=_REPORT_SCHEMA,
        max_rounds=2,
        escalate_on_exhaustion=False,
    )

    ic_memory_update: dict[str, Any] = {
        "enabled": False,
        "saved_count": 0,
        "closed_trades_saved": 0,
        "killed_threads_saved": 0,
        "skipped_duplicates": 0,
        "memory_ids": [],
    }
    if update_ic_memory and (
        store is not None or _resolve_optional_db_url(db_url) is not None
    ):
        ic_memory_update = neuros.step(
            "update-ic-memory",
            fn=lambda: _update_ic_memory_post_mortem(
                resolved_date=resolved_date,
                fills_csv_path=fills_csv_path,
                scores=scores,
                store=store,
                db_url=db_url,
            ),
            args=[],
        )

    metadata: dict[str, Any] = {
        "date": resolved_date,
        "status": loop_result["status"],
        "live_synced": bool(sync_meta.get("live_synced", False)),
        "sync_meta": sync_meta,
        "ic_memory_update": ic_memory_update,
    }
    if snapshot is not None:
        metadata["account_equity"] = snapshot.get("account", {}).get("equity")
        metadata["position_count"] = len(snapshot.get("positions", []))

    rec = neuros.artifact(
        "twice-weekly-report",
        kind="report",
        content=loop_result,
        metadata=metadata,
    )
    return rec
