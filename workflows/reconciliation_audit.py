"""Level-2 reconciliation-audit workflow.

Runs hourly at :45 PT.  All reconciliation work is deterministic (neuros.step).
If discrepancies or limit breaches are found, escalates to a Paperclip approval
gate so a human can review before any corrective action is taken.

Domain logic lives in src/reconciler.py and src/policy.py — no neuros imports there.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from typing import Any

from src.connectors.portfolio_sync import load_portfolio_snapshot
from src.reconciler import Reconciler, ReconciliationReport
from workflows._neuros_compat import neuros
from workflows._position_helpers import total_active_risk_usd


def _run_reconcile(
    data_json_path: str,
    fills_csv_path: str,
    review_log_path: str,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reconciler = Reconciler()
    if snapshot is not None:
        with open(fills_csv_path, "r", encoding="utf-8", newline="") as f:
            fills = list(csv.DictReader(f))
        with open(review_log_path, "r", encoding="utf-8", newline="") as f:
            review_rows = list(csv.DictReader(f))
        report: ReconciliationReport = reconciler.reconcile(snapshot, fills, review_rows)
    else:
        report = reconciler.reconcile_files(
            data_json_path, fills_csv_path, review_log_path
        )
    return {
        "clean": report.clean,
        "discrepancy_count": len(report.discrepancies),
        "discrepancies": [
            {"category": d.category, "severity": d.severity, "message": d.message}
            for d in report.discrepancies
        ],
        "fills_checked": report.fills_checked,
        "positions_checked": report.positions_checked,
        "review_open_count": report.review_open_count,
    }


def _check_hard_limits(
    data_json_path: str,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if snapshot is not None:
        data = snapshot
    else:
        with open(data_json_path, encoding="utf-8") as f:
            data = json.load(f)

    positions = data.get("positions", [])
    total_active_risk = total_active_risk_usd(positions)
    kill_switch_balance = float(data.get("account", {}).get("equity", 9999))

    from src.policy import (
        KILL_SWITCH_HALF_SIZE_USD,
        KILL_SWITCH_STOP_TRADING_USD,
        MAX_ACCOUNT_ACTIVE_RISK_USD,
    )

    breaches = []
    if total_active_risk > MAX_ACCOUNT_ACTIVE_RISK_USD:
        breaches.append(
            f"active_risk ${total_active_risk:.2f} > limit ${MAX_ACCOUNT_ACTIVE_RISK_USD}"
        )
    if kill_switch_balance <= KILL_SWITCH_STOP_TRADING_USD:
        breaches.append(
            f"kill_switch_stop equity ${kill_switch_balance:.2f} <= ${KILL_SWITCH_STOP_TRADING_USD}"
        )
    elif kill_switch_balance <= KILL_SWITCH_HALF_SIZE_USD:
        breaches.append(
            f"kill_switch_half equity ${kill_switch_balance:.2f} <= ${KILL_SWITCH_HALF_SIZE_USD}"
        )

    return {"breaches": breaches, "total_active_risk_usd": total_active_risk}


@neuros.workflow(name="reconciliation-audit", project="trading-council", token_budget=0)
def run_reconciliation_audit(
    data_json_path: str = "data.json",
    fills_csv_path: str = "journal/fills.csv",
    review_log_path: str = "journal/review-log.csv",
    *,
    live_sync: bool = False,
    connector: Any | None = None,
) -> dict[str, Any]:
    """Hourly read-only reconciliation audit (:45 PT).

    All steps are deterministic (0 tokens).  Escalates to Paperclip approval
    if discrepancies or hard-limit breaches are detected.  When ``live_sync=True``,
    refreshes account/positions from ``RobinhoodMCPConnector`` before reconciling.
    """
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

    reconcile_result: dict = neuros.step(
        "reconcile-files",
        fn=_run_reconcile,
        args=[data_json_path, fills_csv_path, review_log_path, snapshot]
        if snapshot is not None
        else [data_json_path, fills_csv_path, review_log_path],
    )

    limits_result: dict = neuros.step(
        "check-hard-limits",
        fn=_check_hard_limits,
        args=[data_json_path, snapshot] if snapshot is not None else [data_json_path],
    )

    needs_escalation = (
        reconcile_result["discrepancy_count"] > 0 or bool(limits_result["breaches"])
    )

    if needs_escalation:
        neuros.approval(
            "reconciliation-discrepancy",
            summary="Reconciliation audit found discrepancies or hard-limit breaches.",
            details={
                "discrepancies": reconcile_result["discrepancies"],
                "breaches": limits_result["breaches"],
                "review_open_count": reconcile_result["review_open_count"],
            },
        )

    slot = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    rec = neuros.artifact(
        "reconciliation-audit",
        kind="audit",
        content={
            "slot": slot,
            "reconcile": reconcile_result,
            "limits": limits_result,
            "needs_escalation": needs_escalation,
            "live_synced": bool(sync_meta.get("live_synced", False)),
            "sync_meta": sync_meta,
        },
    )
    return rec
