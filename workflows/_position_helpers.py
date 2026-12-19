"""Shared position parsing and risk helpers for Trading Council workflows.

Supports both explicit normalized fields (current_price, stop_price, risk_usd)
and the real data.json schema (price, plan text with stop price, Swing/Active
sleeves, cost/value/shares).
"""

from __future__ import annotations

import re
from typing import Any

ACTIVE_RISK_SLEEVES = frozenset({"active", "swing"})

# Matches stop prices in plan text such as:
#   "Stop: close ≤ $38.40 (GTC stop $36.90 resting); target $46.40"
# Does NOT match "Thesis review at ~$922" or "time stop Dec 22, 2026 close".
_PLAN_STOP_RE = re.compile(
    r"\bstop\b[^;$]*?\$\s*(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def extract_current_price(position: dict[str, Any]) -> float | None:
    """Return current price from 'current_price' or real data.json 'price'."""
    cp = _to_float(position.get("current_price"))
    if cp is not None:
        return cp
    return _to_float(position.get("price"))


def extract_stop_price(position: dict[str, Any]) -> float | None:
    """Return stop price from 'stop_price' or parsed from real data.json 'plan'."""
    sp = _to_float(position.get("stop_price"))
    if sp is not None:
        return sp
    plan = position.get("plan")
    if isinstance(plan, str) and plan:
        match = _PLAN_STOP_RE.search(plan)
        if match:
            try:
                return float(match.group(1).replace(",", ""))
            except ValueError:
                return None
    return None


def is_active_risk_sleeve(position: dict[str, Any]) -> bool:
    """Return True if the position belongs to Active or Swing sleeve."""
    sleeve = str(position.get("sleeve", "")).strip().lower()
    return sleeve in ACTIVE_RISK_SLEEVES


def compute_position_risk_usd(position: dict[str, Any]) -> float:
    """Estimate active risk in USD for a position in an Active/Swing sleeve.

    Priority:
      1. Explicit ``risk_usd`` if present.
      2. Conservative stop-based risk using ``stop_price`` (or parsed ``plan`` stop)
         against ``cost`` / ``value`` (and ``shares``).
      3. Conservative full position exposure (``cost`` or ``value``) if no stop is
         defined.
    """
    explicit = _to_float(position.get("risk_usd"))
    if explicit is not None:
        return max(0.0, explicit)

    cost = _to_float(position.get("cost"))
    value = _to_float(position.get("value"))
    shares = _to_float(position.get("shares"))
    stop_price = extract_stop_price(position)
    side = str(position.get("side", "long")).strip().lower()

    if stop_price is not None and shares is not None and shares > 0:
        stop_value = stop_price * shares
        candidates = [v for v in (cost, value) if v is not None]
        if not candidates:
            cp = extract_current_price(position)
            if cp is not None:
                candidates.append(cp * shares)
        if candidates:
            if side == "short":
                ref_value = min(candidates)
                return round(max(0.0, stop_value - ref_value), 2)
            ref_value = max(candidates)
            return round(max(0.0, ref_value - stop_value), 2)

    # Conservative fallback: unstopped Active/Swing position puts full exposure at risk
    fallback = max((v for v in (cost, value) if v is not None), default=0.0)
    return round(max(0.0, fallback), 2)


def total_active_risk_usd(positions: list[dict[str, Any]]) -> float:
    """Sum risk across all Active and Swing sleeve positions."""
    return round(
        sum(compute_position_risk_usd(p) for p in positions if is_active_risk_sleeve(p)),
        2,
    )
