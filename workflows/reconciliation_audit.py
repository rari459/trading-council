"""Level-2 reconciliation-audit workflow.

Runs hourly at :45 PT.  All reconciliation work is deterministic (neuros.step).
If discrepancies or limit breaches are found, escalates to a Paperclip approval
gate so a human can review before any corrective action is taken.

Domain logic lives in src/reconciler.py and src/policy.py — no neuros imports there.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import neuros
from src.reconciler import Reconciler, ReconciliationReport
from src.policy import PolicyEngine, AccountState, Sleeve


def _load_account_state(data_json_path: str, fills_csv_path: str) -> dict[str, Any]:
    import json, csv
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)
    with open(fills_csv_path, encoding="utf-8", newline="") as f:
        fills = list(csv.DictReader(f))
    return {"data": data, "fills": fills}


def _run_reconcile(data_json_path: str, fills_csv_path: str, review_log_path: str) -> dict[str, Any]:
    report: ReconciliationReport = Reconciler().reconcile_files(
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


def _check_hard_limits(data_json_path: str) -> dict[str, Any]:
    import json
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)

    positions = data.get("positions", [])
    total_active_risk = sum(
        float(p.get("risk_usd", 0)) for p in positions
        if str(p.get("sleeve", "")).lower() == "active"
    )
    kill_switch_balance = float(data.get("account", {}).get("equity", 9999))

    from src.policy import KILL_SWITCH_STOP_TRADING_USD, KILL_SWITCH_HALF_SIZE_USD, MAX_ACCOUNT_ACTIVE_RISK_USD
    breaches = []
    if total_active_risk > MAX_ACCOUNT_ACTIVE_RISK_USD:
        breaches.append(f"active_risk ${total_active_risk:.2f} > limit ${MAX_ACCOUNT_ACTIVE_RISK_USD}")
    if kill_switch_balance <= KILL_SWITCH_STOP_TRADING_USD:
        breaches.append(f"kill_switch_stop equity ${kill_switch_balance:.2f} <= ${KILL_SWITCH_STOP_TRADING_USD}")
    elif kill_switch_balance <= KILL_SWITCH_HALF_SIZE_USD:
        breaches.append(f"kill_switch_half equity ${kill_switch_balance:.2f} <= ${KILL_SWITCH_HALF_SIZE_USD}")

    return {"breaches": breaches, "total_active_risk_usd": total_active_risk}


@neuros.workflow(name="reconciliation-audit", project="trading-council", token_budget=0)
def run_reconciliation_audit(
    data_json_path: str = "data.json",
    fills_csv_path: str = "journal/fills.csv",
    review_log_path: str = "journal/review-log.csv",
) -> dict[str, Any]:
    """Hourly read-only reconciliation audit (:45 PT).

    All steps are deterministic (0 tokens).  Escalates to Paperclip approval
    if discrepancies or hard-limit breaches are detected.
    """
    reconcile_result: dict = neuros.step(
        "reconcile-files",
        fn=_run_reconcile,
        args=[data_json_path, fills_csv_path, review_log_path],
    )

    limits_result: dict = neuros.step(
        "check-hard-limits",
        fn=_check_hard_limits,
        args=[data_json_path],
    )

    needs_escalation = (
        reconcile_result["discrepancy_count"] > 0
        or bool(limits_result["breaches"])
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
        },
    )
    return rec
