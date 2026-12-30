"""Live Robinhood MCP portfolio sync and offline data.json fallback helper.

Pure-Python domain module (zero ``neuros`` imports). Used by Trading Council
workflows and CLI entrypoints to refresh account/position snapshots from
``RobinhoodMCPConnector`` when ``live_sync=True``, while falling back cleanly
to ``data.json`` when offline or disabled.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.connectors.robinhood_mcp import (
    RobinhoodMCPConnector,
    _compute_position_risk_usd,
    _first_float,
    _to_finite_float,
)
from src.deliberation.providers import TradeProposal
from src.policy import AccountState, WashSaleRecord

logger = logging.getLogger("trading_council.portfolio_sync")

_NON_ACTIVE_SLEEVES = frozenset({"long-term", "long_term", "cash parking", "cash_parking"})
_EXPERIMENTAL_SLEEVES = frozenset({"experimental"})
_METADATA_KEYS = ("sleeve", "strategy", "plan", "stop_price", "risk_usd", "dte", "instrument_type")


def _load_base_data_json(data_json_path: str | Path) -> dict[str, Any]:
    path = Path(data_json_path)
    with open(path, encoding="utf-8") as f:
        loaded = json.load(f)
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(loaded).__name__}")
    return loaded


def _merge_position_metadata(
    live_positions: Sequence[Mapping[str, Any]],
    base_positions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Preserve data.json sleeve/strategy/stop metadata on live MCP positions."""
    base_by_ticker: dict[str, Mapping[str, Any]] = {}
    for pos in base_positions:
        ticker = str(pos.get("ticker", "") or "").strip().upper()
        if ticker and ticker not in base_by_ticker:
            base_by_ticker[ticker] = pos

    merged: list[dict[str, Any]] = []
    for raw_pos in live_positions:
        pos = dict(raw_pos)
        ticker = str(pos.get("ticker", "") or "").strip().upper()
        if ticker:
            pos["ticker"] = ticker
        base = base_by_ticker.get(ticker)
        if base is not None:
            for key in _METADATA_KEYS:
                live_val = pos.get(key)
                if live_val is None or (isinstance(live_val, str) and not live_val.strip()):
                    if key in base and base[key] is not None:
                        pos[key] = base[key]
        merged.append(pos)
    return merged


def load_portfolio_snapshot(
    data_json_path: str | Path = "data.json",
    *,
    live_sync: bool = False,
    connector: RobinhoodMCPConnector | None = None,
    fallback_on_error: bool = True,
) -> dict[str, Any]:
    """Load portfolio snapshot from ``data.json``, optionally syncing via Robinhood MCP.

    When ``live_sync=False``, reads ``data.json`` deterministically with zero
    network calls. When ``live_sync=True``, refreshes ``account`` and
    ``positions`` from ``connector`` (or a default read-only
    ``RobinhoodMCPConnector(live_writes_enabled=False)``), preserving local
    ``sleeve`` / ``strategy`` / ``plan`` / ``stop_price`` annotations and
    ``closed`` / ``trades`` / ``strategies`` sections from ``data.json``.
    """
    base_exists = Path(data_json_path).exists()
    if base_exists or not live_sync:
        base_data = _load_base_data_json(data_json_path)
    else:
        base_data = {
            "account": {},
            "positions": [],
            "closed": [],
            "trades": [],
            "strategies": [],
        }

    snapshot: dict[str, Any] = {
        **base_data,
        "account": dict(base_data.get("account") or {}),
        "positions": [dict(p) for p in (base_data.get("positions") or [])],
        "closed": list(base_data.get("closed") or []),
        "trades": list(base_data.get("trades") or []),
        "strategies": list(base_data.get("strategies") or []),
        "sync_meta": {
            "source": "data.json",
            "live_synced": False,
            "error": None,
        },
    }

    if not live_sync:
        return snapshot

    active_connector = connector or RobinhoodMCPConnector(live_writes_enabled=False)
    try:
        live_account = active_connector.get_account_snapshot()
        live_positions = active_connector.get_positions()
    except Exception as exc:
        if not fallback_on_error or not base_exists:
            raise
        logger.warning("Live portfolio sync failed (%s); falling back to %s", exc, data_json_path)
        snapshot["sync_meta"] = {
            "source": "data.json",
            "live_synced": False,
            "error": str(exc),
        }
        return snapshot

    merged_account = dict(snapshot["account"])
    merged_account.update(live_account)
    merged_positions = _merge_position_metadata(live_positions, snapshot["positions"])

    snapshot["account"] = merged_account
    snapshot["positions"] = merged_positions
    snapshot["sync_meta"] = {
        "source": "robinhood_mcp",
        "live_synced": True,
        "error": None,
    }
    return snapshot


def build_account_state_from_snapshot(
    snapshot: Mapping[str, Any],
    *,
    connector: RobinhoodMCPConnector | None = None,
    new_trades_this_week: int = 0,
    day_trades_last_5_trading_days: int = 0,
    recent_loss_sales: Sequence[WashSaleRecord] = (),
) -> AccountState:
    """Build ``src.policy.AccountState`` from a normalized portfolio snapshot."""
    account = dict(snapshot.get("account") or {})
    positions = [dict(p) for p in (snapshot.get("positions") or [])]

    if connector is not None:
        return connector.build_account_state(
            snapshot=account,
            positions=positions,
            new_trades_this_week=new_trades_this_week,
            day_trades_last_5_trading_days=day_trades_last_5_trading_days,
            recent_loss_sales=recent_loss_sales,
        )

    equity = _to_finite_float(account.get("equity"))
    if equity is None:
        equity = _first_float(account, ("total_equity", "portfolio_equity", "total"))
    if equity is None:
        raise ValueError("Portfolio snapshot missing numeric account 'equity'.")

    open_active_risk_usd = 0.0
    open_active_positions = 0
    open_experimental_value_usd = 0.0

    for pos in positions:
        sleeve = str(pos.get("sleeve", "") or "").strip().lower()
        if sleeve in _NON_ACTIVE_SLEEVES:
            continue
        if sleeve in _EXPERIMENTAL_SLEEVES:
            val = _first_float(pos, ("value", "cost")) or 0.0
            open_experimental_value_usd += max(0.0, val)
            open_active_risk_usd += _compute_position_risk_usd(pos)
        else:
            open_active_positions += 1
            open_active_risk_usd += _compute_position_risk_usd(pos)

    return AccountState(
        equity_usd=round(equity, 2),
        open_active_risk_usd=round(open_active_risk_usd, 2),
        open_active_positions=open_active_positions,
        open_experimental_value_usd=round(open_experimental_value_usd, 2),
        new_trades_this_week=new_trades_this_week,
        day_trades_last_5_trading_days=day_trades_last_5_trading_days,
        recent_loss_sales=tuple(recent_loss_sales),
    )


def proposal_to_order_params(
    proposal: TradeProposal,
    *,
    account_nickname: str = "MCP",
) -> dict[str, Any]:
    """Build Robinhood MCP ``order_params`` consistent with a ``TradeProposal``."""
    params: dict[str, Any] = {
        "symbol": proposal.ticker,
        "side": proposal.side,
        "notional_usd": proposal.notional_usd,
        "account_nickname": account_nickname,
        "order_type": "limit" if proposal.entry_price is not None else "market",
    }
    if proposal.entry_price is not None:
        params["limit_price"] = proposal.entry_price
    if proposal.stop_price is not None:
        params["stop_price"] = proposal.stop_price
    return params
