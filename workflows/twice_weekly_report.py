"""Level-2 twice-weekly-report workflow.

Runs Mon/Thu at 05:52 PT.

Flow:
  1. Deterministic step: score strategies from fills (src/scorer.py).
  2. bounded_review_loop: producer drafts the report, reviewer checks it.
     Both agent steps benefit from SHA-256 input-hash caching (0-token skip).
  3. Artifact: persist the reviewed report.

Domain logic lives in src/scorer.py — no neuros imports there.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import neuros
from capabilities import bounded_review_loop
from src.scorer import StrategyScorer


def _score_strategies(fills_csv_path: str, data_json_path: str) -> dict[str, Any]:
    scorer = StrategyScorer()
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


@neuros.workflow(name="twice-weekly-report", project="trading-council", token_budget=50_000)
def run_twice_weekly_report(
    run_date: str | None = None,
    fills_csv_path: str = "journal/fills.csv",
    data_json_path: str = "data.json",
) -> dict[str, Any]:
    """Mon/Thu 05:52 PT: scorer → agent draft → bounded_review_loop → artifact."""
    resolved_date = run_date or date.today().isoformat()

    scores: dict = neuros.step(
        "score-strategies",
        fn=_score_strategies,
        args=[fills_csv_path, data_json_path],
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

    rec = neuros.artifact(
        "twice-weekly-report",
        kind="report",
        content=loop_result,
        metadata={"date": resolved_date, "status": loop_result["status"]},
    )
    return rec
