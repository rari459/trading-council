"""Level-2 daily-council-pass workflow.

Runs weekdays at 10:31 PT.

Flow:
  1. Deterministic step: load positions and open issues (read-only).
  2. Deterministic step: policy check against hard limits.
  3. Agent step (bounded, cached): draft council-pass summary.
     Identical inputs → 0-token cache hit; skip logged but no tokens spent.
  4. Artifact: persist the signed draft.

Domain logic lives in src/policy.py — no neuros imports there.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import neuros
from src.policy import PolicyEngine, AccountState, Sleeve, InstrumentType, KillSwitchLevel


def _load_positions(data_json_path: str) -> dict[str, Any]:
    import json
    with open(data_json_path, encoding="utf-8") as f:
        data = json.load(f)
    return {
        "positions": data.get("positions", []),
        "account": data.get("account", {}),
        "strategies": data.get("strategies", []),
    }


def _policy_check(positions_data: dict[str, Any]) -> dict[str, Any]:
    from src.policy import (
        MAX_ACCOUNT_ACTIVE_RISK_USD,
        KILL_SWITCH_STOP_TRADING_USD,
        KILL_SWITCH_HALF_SIZE_USD,
        MIN_LONG_OPTION_DTE,
        BANNED_TICKERS,
    )
    positions = positions_data.get("positions", [])
    account = positions_data.get("account", {})
    equity = float(account.get("equity", 9999))

    total_active_risk = sum(
        float(p.get("risk_usd", 0)) for p in positions
        if str(p.get("sleeve", "")).lower() == "active"
    )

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


def _draft_council_pass(policy_check: dict[str, Any], positions_data: dict[str, Any], run_date: str) -> tuple[dict[str, Any], int]:
    """Stub agent function — replace body with real model call in production."""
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
) -> dict[str, Any]:
    """Weekday 10:31 PT council pass: deterministic checks → cached agent draft → artifact.

    Identical inputs (same positions snapshot) → 0-token skip on the agent step.
    """
    resolved_date = run_date or date.today().isoformat()

    positions_data: dict = neuros.step(
        "load-positions",
        fn=_load_positions,
        args=[data_json_path],
    )

    policy_result: dict = neuros.step(
        "policy-check",
        fn=_policy_check,
        args=[positions_data],
    )

    draft: dict = neuros.agent(
        "draft-council-pass",
        fn=_draft_council_pass,
        inputs={
            "policy_check": policy_result,
            "positions_data": positions_data,
            "run_date": resolved_date,
        },
        schema=_PASS_SCHEMA,
    )

    rec = neuros.artifact(
        "daily-council-pass",
        kind="council-pass",
        content=draft,
        metadata={"date": resolved_date},
    )
    return rec
