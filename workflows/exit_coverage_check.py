"""Level-2 exit-coverage-check workflow.

Runs weekdays at 12:50 PT.  Read-only alerting check — zero broker orders.

Checks:
  1. Positions with stops that are past their stop price.
  2. Long options approaching 21-DTE (the minimum per COUNCIL.md hard limits).
  3. Kill-switch state (equity thresholds).

All work is deterministic (neuros.step, 0 tokens).  Alerts are surfaced as an
artifact; the caller (or a human monitoring the inbox) decides whether to act.
No orders are placed: this workflow is an alerting fallback, not execution coverage.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import neuros
from src.policy import (
    KILL_SWITCH_STOP_TRADING_USD,
    KILL_SWITCH_HALF_SIZE_USD,
    MIN_LONG_OPTION_DTE,
)


def _check_stops(data_json_path: str) -> list[dict[str, Any]]:
    import json
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)
    alerts = []
    for p in data.get("positions", []):
        ticker = str(p.get("ticker", "")).upper()
        current_price = p.get("current_price")
        stop_price = p.get("stop_price")
        side = str(p.get("side", "long")).lower()
        if current_price is None or stop_price is None:
            continue
        try:
            cp = float(current_price)
            sp = float(stop_price)
        except (TypeError, ValueError):
            continue
        breached = (side == "long" and cp <= sp) or (side == "short" and cp >= sp)
        if breached:
            alerts.append({
                "kind": "stop_breach",
                "ticker": ticker,
                "current_price": cp,
                "stop_price": sp,
                "side": side,
            })
    return alerts


def _check_dte(data_json_path: str) -> list[dict[str, Any]]:
    import json
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)
    alerts = []
    for p in data.get("positions", []):
        ticker = str(p.get("ticker", "")).upper()
        dte = p.get("dte")
        instrument_type = str(p.get("instrument_type", "")).lower()
        if dte is None:
            continue
        try:
            dte_val = float(dte)
        except (TypeError, ValueError):
            continue
        if instrument_type == "long_option" and dte_val < MIN_LONG_OPTION_DTE:
            alerts.append({
                "kind": "dte_breach",
                "ticker": ticker,
                "dte": dte_val,
                "min_dte": MIN_LONG_OPTION_DTE,
            })
    return alerts


def _check_kill_switch(data_json_path: str) -> dict[str, Any]:
    import json
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)
    equity = float(data.get("account", {}).get("equity", 9999))
    if equity <= KILL_SWITCH_STOP_TRADING_USD:
        level = "stop_new_trades"
    elif equity <= KILL_SWITCH_HALF_SIZE_USD:
        level = "half_size"
    else:
        level = "normal"
    return {"equity": equity, "kill_switch_level": level}


@neuros.workflow(name="exit-coverage-check", project="trading-council", token_budget=0)
def run_exit_coverage_check(
    data_json_path: str = "data.json",
) -> dict[str, Any]:
    """Weekday 12:50 PT read-only alerting check.  Zero broker orders placed.

    Checks stops, 21-DTE long options, and kill-switch state.  Surfaces alerts
    as an artifact for human review; never places orders.
    """
    stop_alerts: list = neuros.step(
        "check-stops",
        fn=_check_stops,
        args=[data_json_path],
    )

    dte_alerts: list = neuros.step(
        "check-dte",
        fn=_check_dte,
        args=[data_json_path],
    )

    kill_switch: dict = neuros.step(
        "check-kill-switch",
        fn=_check_kill_switch,
        args=[data_json_path],
    )

    all_alerts = stop_alerts + dte_alerts
    slot = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")

    rec = neuros.artifact(
        "exit-coverage-check",
        kind="alert",
        content={
            "slot": slot,
            "stop_alerts": stop_alerts,
            "dte_alerts": dte_alerts,
            "kill_switch": kill_switch,
            "alert_count": len(all_alerts),
            "needs_attention": bool(all_alerts) or kill_switch["kill_switch_level"] != "normal",
        },
    )
    return rec
