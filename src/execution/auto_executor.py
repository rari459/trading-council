"""Fail-closed auto-execution pipeline for Trading Council v3 IC threads.

Converts ``CONSENSUS_APPROVED`` Investment Committee ``trade_pick`` memos into
``OrderIntent`` objects, enforces ``PolicyEngine`` hard limits, verifies
``TRADING_COUNCIL_LIVE_EXECUTION=1`` and Robinhood ``agentic_allowed``, runs
duplicate-order + ``review_*_order`` -> ``place_*_order`` checks via
``RobinhoodMCPConnector``, and persists complete ``policy_audit_json`` and
``execution_audit_json`` records onto ``research_threads`` via ``CouncilStore``.

Domain isolation: zero ``neuros`` imports.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Mapping

from src.connectors.robinhood_mcp import RobinhoodMCPConnector
from src.council_store import CouncilStore
from src.deliberation.ic_models import InvestmentMemo
from src.policy import (
    AccountState,
    InstrumentType,
    OrderIntent,
    PolicyDecision,
    PolicyEngine,
    Sleeve,
    _normalize_ticker,
)

LIVE_EXECUTION_ENV_VAR = "TRADING_COUNCIL_LIVE_EXECUTION"

_BUY_ACTIONS = frozenset({"buy", "buy_to_open", "buy_to_close"})
_SELL_ACTIONS = frozenset({"sell", "sell_to_open", "sell_to_close"})
_CLOSING_ACTIONS = frozenset({"buy_to_close", "sell_to_close"})

_STOCK_ASSET_TYPES = frozenset({"stock", "equity", "etf", "shares"})
_OPTION_ASSET_TYPES = frozenset({"option", "long_option", "call", "put"})

_OPTION_INSTRUMENTS = frozenset(
    {
        InstrumentType.LONG_OPTION,
        InstrumentType.DEBIT_SPREAD,
        InstrumentType.CREDIT_SPREAD,
        InstrumentType.SHORT_OPTION,
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_live_execution_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True strictly when TRADING_COUNCIL_LIVE_EXECUTION == '1'."""
    source = env if env is not None else os.environ
    return str(source.get(LIVE_EXECUTION_ENV_VAR, "")).strip() == "1"


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _extract_memo_fields(
    memo_revision: Mapping[str, Any] | InvestmentMemo,
) -> tuple[str, str | None, dict[str, Any]]:
    """Extract (memo_kind, symbol, trade_params) from an InvestmentMemo or store dict."""
    if isinstance(memo_revision, InvestmentMemo):
        return (
            memo_revision.memo_kind.strip().lower(),
            memo_revision.symbol,
            dict(memo_revision.trade_params or {}),
        )
    if not isinstance(memo_revision, Mapping):
        raise ValueError(
            f"memo_revision must be a mapping or InvestmentMemo, got {type(memo_revision).__name__}"
        )

    raw_kind = str(memo_revision.get("memo_kind", "") or "").strip().lower()
    raw_symbol = memo_revision.get("symbol")
    symbol = str(raw_symbol).strip().upper() if isinstance(raw_symbol, str) and raw_symbol.strip() else None

    raw_params = memo_revision.get("trade_params")
    if raw_params is None and memo_revision.get("trade_params_json") is not None:
        json_val = memo_revision.get("trade_params_json")
        if isinstance(json_val, str):
            try:
                raw_params = json.loads(json_val)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid trade_params_json: {exc}") from exc
        elif isinstance(json_val, Mapping):
            raw_params = json_val

    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, Mapping):
        params = dict(raw_params)
    else:
        raise ValueError(
            f"trade_params must be a mapping, got {type(raw_params).__name__}"
        )
    return raw_kind, symbol, params


def _parse_sleeve(raw_sleeve: Any) -> Sleeve:
    if raw_sleeve is None or (isinstance(raw_sleeve, str) and not raw_sleeve.strip()):
        return Sleeve.ACTIVE
    if isinstance(raw_sleeve, Sleeve):
        return raw_sleeve
    normalized = str(raw_sleeve).strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "active": Sleeve.ACTIVE,
        "long_term": Sleeve.LONG_TERM,
        "longterm": Sleeve.LONG_TERM,
        "experimental": Sleeve.EXPERIMENTAL,
    }
    if normalized not in mapping:
        raise ValueError(f"Unsupported sleeve {raw_sleeve!r}")
    return mapping[normalized]


def _parse_instrument(asset_type: str, action: str, *, is_closing: bool, is_short_sale: bool) -> InstrumentType:
    normalized = asset_type.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in _STOCK_ASSET_TYPES:
        if is_short_sale:
            return InstrumentType.SHORT_STOCK
        return InstrumentType.STOCK
    if normalized == "short_stock":
        return InstrumentType.SHORT_STOCK
    if normalized == "debit_spread":
        return InstrumentType.DEBIT_SPREAD
    if normalized == "credit_spread":
        return InstrumentType.CREDIT_SPREAD
    if normalized == "short_option":
        return InstrumentType.SHORT_OPTION
    if normalized in _OPTION_ASSET_TYPES:
        if action in ("sell", "sell_to_open") and not is_closing:
            return InstrumentType.SHORT_OPTION
        return InstrumentType.LONG_OPTION
    raise ValueError(f"Unsupported asset_type {asset_type!r} for trade_pick execution")


def _resolve_dte(trade_params: Mapping[str, Any], resolved_date: date) -> int | None:
    dte = _to_int(trade_params.get("dte"))
    if dte is not None:
        return dte
    exp_raw = trade_params.get("expiration_date") or trade_params.get("expiration")
    if isinstance(exp_raw, str) and exp_raw.strip():
        try:
            exp_date = date.fromisoformat(exp_raw.strip()[:10])
            return (exp_date - resolved_date).days
        except ValueError:
            return None
    return None


def memo_to_order_intent(
    memo_revision: Mapping[str, Any] | InvestmentMemo,
    *,
    symbol: str | None = None,
    trade_date: date | None = None,
) -> OrderIntent | None:
    """Map a ``CONSENSUS_APPROVED`` memo revision to an ``OrderIntent``.

    Returns ``None`` for non-order ``strategy`` memos so the pipeline can record
    them cleanly without attempting brokerage execution. Raises ``ValueError``
    (fail-closed) for malformed ``trade_pick`` memos.
    """
    memo_kind, memo_symbol, params = _extract_memo_fields(memo_revision)
    if memo_kind == "strategy":
        return None
    if memo_kind != "trade_pick":
        raise ValueError(
            f"Unsupported memo_kind {memo_kind!r}; expected 'trade_pick' or 'strategy'"
        )

    ticker_raw = (
        symbol
        or memo_symbol
        or params.get("symbol")
        or params.get("ticker")
        or params.get("underlying_symbol")
        or params.get("chain_symbol")
    )
    if not isinstance(ticker_raw, str) or not ticker_raw.strip():
        raise ValueError("trade_pick memo missing ticker/symbol")
    ticker = _normalize_ticker(ticker_raw)

    action_raw = str(params.get("action", "") or "").strip().lower().replace("-", "_")
    if action_raw in _BUY_ACTIONS:
        side = "buy"
    elif action_raw in _SELL_ACTIONS:
        side = "sell"
    else:
        raise ValueError(f"trade_pick memo has invalid action {params.get('action')!r}")

    asset_type_raw = str(params.get("asset_type", "") or "").strip()
    if not asset_type_raw:
        raise ValueError("trade_pick memo missing asset_type")

    is_closing = bool(params.get("is_closing")) or action_raw in _CLOSING_ACTIONS
    is_short_sale = bool(params.get("short_sale"))
    instrument = _parse_instrument(
        asset_type_raw,
        action_raw,
        is_closing=is_closing,
        is_short_sale=is_short_sale,
    )
    sleeve = _parse_sleeve(params.get("sleeve"))

    entry_price = _to_finite_float(params.get("entry_price"))
    stop_price = _to_finite_float(params.get("stop_price"))
    quantity = _to_finite_float(params.get("quantity"))
    explicit_notional = _to_finite_float(params.get("notional_usd"))
    explicit_risk = _to_finite_float(params.get("risk_usd"))

    is_option = instrument in _OPTION_INSTRUMENTS
    contract_multiplier = 100.0 if is_option else 1.0

    # Derive notional_usd fail-closed
    computed_notional: float | None = None
    if quantity is not None and quantity > 0 and entry_price is not None and entry_price > 0:
        computed_notional = quantity * entry_price * contract_multiplier

    if explicit_notional is not None:
        if computed_notional is not None:
            tol = max(0.01, computed_notional * 1e-4)
            if abs(explicit_notional - computed_notional) > tol:
                raise ValueError(
                    f"trade_pick memo notional_usd ({explicit_notional}) mismatches "
                    f"quantity * entry_price * multiplier ({computed_notional})"
                )
            notional_usd = max(explicit_notional, computed_notional)
        else:
            notional_usd = explicit_notional
    elif computed_notional is not None:
        notional_usd = computed_notional
    elif (
        explicit_risk is not None
        and explicit_risk > 0
        and entry_price is not None
        and entry_price > 0
        and stop_price is not None
        and abs(entry_price - stop_price) > 0
        and not is_option
    ):
        implied_shares = explicit_risk / abs(entry_price - stop_price)
        notional_usd = implied_shares * entry_price
    elif explicit_risk is not None and explicit_risk > 0 and is_option:
        notional_usd = explicit_risk
    else:
        raise ValueError(
            "trade_pick memo cannot derive positive notional_usd "
            "(provide notional_usd, quantity + entry_price, or risk_usd + entry_price + stop_price)"
        )

    if notional_usd <= 0:
        raise ValueError(f"Derived notional_usd must be > 0, got {notional_usd}")

    # Derive risk_usd fail-closed
    if explicit_risk is not None:
        risk_usd = explicit_risk
    elif is_option:
        # Conservative fail-closed default for options: full premium at risk
        risk_usd = notional_usd
    elif quantity is not None and quantity > 0 and entry_price is not None and stop_price is not None:
        risk_usd = abs(entry_price - stop_price) * quantity
    else:
        # Conservative fallback: full notional at risk if no stop distance available
        risk_usd = notional_usd

    if risk_usd < 0:
        raise ValueError(f"Derived risk_usd must be >= 0, got {risk_usd}")
    if not is_closing and risk_usd <= 0:
        raise ValueError(
            f"Non-closing trade_pick memo must have risk_usd > 0, got {risk_usd}"
        )

    resolved_date = trade_date or date.today()
    open_interest = _to_int(params.get("open_interest"))
    bid_price = _to_finite_float(params.get("bid_price") if "bid_price" in params else params.get("bid"))
    ask_price = _to_finite_float(params.get("ask_price") if "ask_price" in params else params.get("ask"))
    dte = _resolve_dte(params, resolved_date) if is_option else None

    return OrderIntent(
        ticker=ticker,
        side=side,
        sleeve=sleeve,
        instrument=instrument,
        notional_usd=round(notional_usd, 2),
        risk_usd=round(risk_usd, 2),
        is_closing=is_closing,
        is_day_trade=bool(params.get("is_day_trade", False)),
        trade_date=resolved_date,
        is_covered=bool(params.get("is_covered", False)),
        open_interest=open_interest,
        bid_price=bid_price,
        ask_price=ask_price,
        dte=dte,
    )


def memo_to_order_params(
    memo_revision: Mapping[str, Any] | InvestmentMemo,
    intent: OrderIntent,
    *,
    account_nickname: str = "MCP",
) -> dict[str, Any]:
    """Build Robinhood MCP ``order_params`` consistent with an ``OrderIntent``."""
    _, _, params = _extract_memo_fields(memo_revision)
    entry_price = _to_finite_float(params.get("entry_price"))
    stop_price = _to_finite_float(params.get("stop_price"))
    quantity = _to_finite_float(params.get("quantity"))

    order_params: dict[str, Any] = {
        "symbol": intent.ticker,
        "side": intent.side,
        "notional_usd": round(intent.notional_usd, 2),
        "account_nickname": params.get("account_nickname") or account_nickname,
        "order_type": "limit" if entry_price is not None else "market",
    }
    if entry_price is not None:
        order_params["limit_price"] = entry_price
    if stop_price is not None:
        order_params["stop_price"] = stop_price
    if quantity is not None and quantity > 0:
        order_params["quantity"] = quantity

    if intent.instrument in _OPTION_INSTRUMENTS:
        order_params["position_effect"] = "close" if intent.is_closing else "open"
        for opt_key in (
            "option_symbol",
            "expiration_date",
            "strike_price",
            "option_type",
        ):
            if params.get(opt_key) is not None:
                order_params[opt_key] = params[opt_key]

    return order_params


def _serialize_policy_decision(
    decision: PolicyDecision,
    intent: OrderIntent,
) -> dict[str, Any]:
    return {
        "allowed": decision.allowed,
        "kill_switch_level": decision.kill_switch_level.value,
        "size_multiplier": decision.size_multiplier,
        "violations": [
            {"rule": v.rule, "message": v.message} for v in decision.violations
        ],
        "violation_rules": list(decision.violation_rules),
        "intent": {
            "ticker": intent.ticker,
            "side": intent.side,
            "sleeve": intent.sleeve.value,
            "instrument": intent.instrument.value,
            "notional_usd": intent.notional_usd,
            "risk_usd": intent.risk_usd,
            "is_closing": intent.is_closing,
            "is_day_trade": intent.is_day_trade,
            "is_covered": intent.is_covered,
            "open_interest": intent.open_interest,
            "bid_price": intent.bid_price,
            "ask_price": intent.ask_price,
            "dte": intent.dte,
            "trade_date": intent.trade_date.isoformat() if intent.trade_date else None,
        },
        "evaluated_at": _utc_now_iso(),
    }


def _advance_account_state(account: AccountState, intent: OrderIntent) -> AccountState:
    """Advance cumulative account state after an allowed non-closing order."""
    if intent.is_closing:
        return account
    added_active_risk = (
        intent.risk_usd
        if intent.sleeve in (Sleeve.ACTIVE, Sleeve.EXPERIMENTAL)
        else 0.0
    )
    added_active_positions = 1 if intent.sleeve == Sleeve.ACTIVE else 0
    added_exp_value = (
        intent.notional_usd if intent.sleeve == Sleeve.EXPERIMENTAL else 0.0
    )
    added_day_trades = 1 if intent.is_day_trade else 0
    return AccountState(
        equity_usd=account.equity_usd,
        open_active_risk_usd=round(account.open_active_risk_usd + added_active_risk, 2),
        open_active_positions=account.open_active_positions + added_active_positions,
        open_experimental_value_usd=round(
            account.open_experimental_value_usd + added_exp_value, 2
        ),
        new_trades_this_week=account.new_trades_this_week + 1,
        day_trades_last_5_trading_days=account.day_trades_last_5_trading_days
        + added_day_trades,
        recent_loss_sales=account.recent_loss_sales,
    )


@dataclass(frozen=True)
class AutoExecutionOutcome:
    """Structured audit outcome for a single v3 IC thread auto-execution pass."""

    thread_id: str
    revision_id: str | None
    memo_kind: str
    symbol: str | None
    status: str
    thread_status: str
    allowed: bool
    dry_run: bool
    live_requested: bool
    agentic_allowed: bool | None
    policy_audit: dict[str, Any] | None = None
    execution_audit: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "revision_id": self.revision_id,
            "memo_kind": self.memo_kind,
            "symbol": self.symbol,
            "status": self.status,
            "thread_status": self.thread_status,
            "allowed": self.allowed,
            "dry_run": self.dry_run,
            "live_requested": self.live_requested,
            "agentic_allowed": self.agentic_allowed,
            "policy_audit": self.policy_audit,
            "execution_audit": self.execution_audit,
            "error": self.error,
        }


class AutoExecutionPipeline:
    """Fail-closed auto-execution pipeline for ``CONSENSUS_APPROVED`` v3 IC threads."""

    def __init__(
        self,
        store: CouncilStore,
        connector: RobinhoodMCPConnector | None = None,
        *,
        policy_engine: PolicyEngine | None = None,
        live_execution: bool | None = None,
        env: Mapping[str, str] | None = None,
        account_nickname: str = "MCP",
    ) -> None:
        self.store = store
        self.connector = connector
        self.policy_engine = policy_engine or (
            connector.policy_engine if connector is not None else PolicyEngine()
        )
        self._live_execution_override = live_execution
        self._env = env
        self.account_nickname = account_nickname

    @property
    def live_execution_enabled(self) -> bool:
        """Return True only when live execution is explicitly enabled."""
        if self._live_execution_override is not None:
            return bool(self._live_execution_override)
        return is_live_execution_enabled(self._env)

    @staticmethod
    def _select_latest_revision(detail: Mapping[str, Any]) -> dict[str, Any] | None:
        revisions = detail.get("revisions") or []
        if not revisions:
            return None
        latest_id = detail.get("latest_revision_id")
        if latest_id:
            for rev in revisions:
                if rev.get("revision_id") == latest_id:
                    return dict(rev)
        return dict(revisions[-1])

    def _resolve_account_snapshot(
        self,
        account_snapshot: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return (snapshot_dict, error_message) without throwing."""
        if account_snapshot is not None:
            return dict(account_snapshot), None
        if self.connector is None:
            return None, None
        try:
            snap = self.connector.get_account_snapshot()
        except Exception as exc:
            return None, f"Failed to fetch Robinhood account snapshot: {exc}"
        if not isinstance(snap, Mapping):
            return None, f"Unexpected account snapshot type: {type(snap).__name__}"
        return dict(snap), None

    def execute_thread(
        self,
        thread_id: str,
        account_state: AccountState,
        *,
        account_snapshot: Mapping[str, Any] | None = None,
        trade_date: date | None = None,
    ) -> AutoExecutionOutcome:
        """Evaluate and (optionally) execute a single ``CONSENSUS_APPROVED`` thread."""
        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        current_status = str(detail.get("status", ""))
        memo_kind = str(detail.get("memo_kind", "trade_pick"))
        symbol = detail.get("symbol")
        live_requested = self.live_execution_enabled
        dry_run = not live_requested

        if current_status != "CONSENSUS_APPROVED":
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=detail.get("latest_revision_id"),
                memo_kind=memo_kind,
                symbol=symbol,
                status="skipped_ineligible_status",
                thread_status=current_status,
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                error=f"Thread status is {current_status!r}; only CONSENSUS_APPROVED threads can execute.",
            )

        latest_rev = self._select_latest_revision(detail)
        if latest_rev is None:
            ts = _utc_now_iso()
            error = "CONSENSUS_APPROVED thread has no persisted memo revision."
            exec_audit = {
                "status": "rejected_invalid_memo",
                "allowed": False,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "error": error,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit={"allowed": False, "error": error, "evaluated_at": ts},
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=None,
                memo_kind=memo_kind,
                symbol=symbol,
                status="rejected_invalid_memo",
                thread_status="CONSENSUS_APPROVED",
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                policy_audit={"allowed": False, "error": error, "evaluated_at": ts},
                execution_audit=exec_audit,
                error=error,
            )

        revision_id = latest_rev.get("revision_id")
        rev_memo_kind = str(latest_rev.get("memo_kind") or memo_kind).strip().lower()

        # 1. Convert memo revision -> OrderIntent (returns None for strategy memos)
        try:
            intent = memo_to_order_intent(
                latest_rev,
                symbol=symbol,
                trade_date=trade_date,
            )
        except ValueError as exc:
            ts = _utc_now_iso()
            error = f"Failed to map memo revision to OrderIntent: {exc}"
            policy_audit = {
                "allowed": False,
                "revision_id": revision_id,
                "error": error,
                "evaluated_at": ts,
            }
            exec_audit = {
                "status": "rejected_invalid_memo",
                "allowed": False,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "revision_id": revision_id,
                "error": error,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind=rev_memo_kind,
                symbol=symbol,
                status="rejected_invalid_memo",
                thread_status="CONSENSUS_APPROVED",
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=error,
            )

        if intent is None:
            ts = _utc_now_iso()
            policy_audit = {
                "allowed": True,
                "memo_kind": "strategy",
                "order_intent": None,
                "skipped": True,
                "reason": "Non-order strategy memo; no brokerage order intent.",
                "evaluated_at": ts,
            }
            exec_audit = {
                "status": "skipped_non_order_strategy",
                "allowed": True,
                "attempted_execution": False,
                "memo_kind": "strategy",
                "revision_id": revision_id,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind="strategy",
                symbol=symbol,
                status="skipped_non_order_strategy",
                thread_status="CONSENSUS_APPROVED",
                allowed=True,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=None,
            )

        # 2. Always run deterministic PolicyEngine.evaluate(intent, account_state)
        decision = self.policy_engine.evaluate(intent, account_state)
        policy_audit = _serialize_policy_decision(decision, intent)
        if not decision.allowed:
            ts = _utc_now_iso()
            reasons = "; ".join(v.message for v in decision.violations) or "Rejected by PolicyEngine."
            exec_audit = {
                "status": "rejected_policy",
                "allowed": False,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "revision_id": revision_id,
                "violation_rules": list(decision.violation_rules),
                "error": reasons,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind=rev_memo_kind,
                symbol=intent.ticker,
                status="rejected_policy",
                thread_status="CONSENSUS_APPROVED",
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=reasons,
            )

        # 3. Inspect Robinhood account snapshot for agentic_allowed (fail-closed)
        snapshot, snap_err = self._resolve_account_snapshot(account_snapshot)
        if snap_err is not None:
            ts = _utc_now_iso()
            exec_audit = {
                "status": "error_transport",
                "allowed": False,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "revision_id": revision_id,
                "agentic_allowed": None,
                "error": snap_err,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind=rev_memo_kind,
                symbol=intent.ticker,
                status="error_transport",
                thread_status="CONSENSUS_APPROVED",
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=None,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=snap_err,
            )

        has_agentic_key = isinstance(snapshot, Mapping) and "agentic_allowed" in snapshot
        raw_agentic = snapshot.get("agentic_allowed") if has_agentic_key else None
        agentic_allowed: bool | None = (
            True if raw_agentic is True else (False if has_agentic_key else None)
        )

        agentic_blocked = False
        agentic_reason = ""
        if has_agentic_key and raw_agentic is not True:
            agentic_blocked = True
            agentic_reason = (
                f"Account snapshot indicates agentic_allowed={raw_agentic!r}; "
                "fail-closed without placing any order."
            )
        elif live_requested and raw_agentic is not True:
            agentic_blocked = True
            agentic_reason = (
                "Account snapshot missing or falsy 'agentic_allowed' flag while "
                f"{LIVE_EXECUTION_ENV_VAR}=1; fail-closed without placing any order."
            )

        if agentic_blocked:
            ts = _utc_now_iso()
            exec_audit = {
                "status": "rejected_agentic_not_allowed",
                "allowed": False,
                "dry_run": dry_run,
                "live_requested": live_requested,
                "agentic_allowed": agentic_allowed,
                "revision_id": revision_id,
                "error": agentic_reason,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind=rev_memo_kind,
                symbol=intent.ticker,
                status="rejected_agentic_not_allowed",
                thread_status="CONSENSUS_APPROVED",
                allowed=False,
                dry_run=dry_run,
                live_requested=live_requested,
                agentic_allowed=agentic_allowed,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=agentic_reason,
            )

        # 4. Connector execution: duplicate open order -> review_*_order -> (optional) place_*_order
        order_params = memo_to_order_params(
            latest_rev,
            intent,
            account_nickname=self.account_nickname,
        )

        if self.connector is None:
            ts = _utc_now_iso()
            if live_requested:
                error = "Live execution requested but no RobinhoodMCPConnector was configured."
                exec_audit = {
                    "status": "error_no_connector",
                    "allowed": False,
                    "dry_run": False,
                    "live_requested": True,
                    "agentic_allowed": agentic_allowed,
                    "revision_id": revision_id,
                    "order_params": order_params,
                    "error": error,
                    "recorded_at": ts,
                }
                self.store.update_thread_status(
                    thread_id,
                    "CONSENSUS_APPROVED",
                    policy_audit=policy_audit,
                    execution_audit=exec_audit,
                )
                return AutoExecutionOutcome(
                    thread_id=thread_id,
                    revision_id=revision_id,
                    memo_kind=rev_memo_kind,
                    symbol=intent.ticker,
                    status="error_no_connector",
                    thread_status="CONSENSUS_APPROVED",
                    allowed=False,
                    dry_run=False,
                    live_requested=True,
                    agentic_allowed=agentic_allowed,
                    policy_audit=policy_audit,
                    execution_audit=exec_audit,
                    error=error,
                )

            exec_audit = {
                "status": "dry_run_no_connector",
                "allowed": True,
                "dry_run": True,
                "live_requested": False,
                "agentic_allowed": agentic_allowed,
                "revision_id": revision_id,
                "order_params": order_params,
                "dry_run_audit": {
                    "status": "dry_run_no_connector",
                    "order_params": order_params,
                    "recorded_at": ts,
                },
                "error": None,
                "recorded_at": ts,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                policy_audit=policy_audit,
                execution_audit=exec_audit,
            )
            return AutoExecutionOutcome(
                thread_id=thread_id,
                revision_id=revision_id,
                memo_kind=rev_memo_kind,
                symbol=intent.ticker,
                status="dry_run_no_connector",
                thread_status="CONSENSUS_APPROVED",
                allowed=True,
                dry_run=True,
                live_requested=False,
                agentic_allowed=agentic_allowed,
                policy_audit=policy_audit,
                execution_audit=exec_audit,
                error=None,
            )

        exec_res = self.connector.execute_order(
            intent,
            account_state,
            order_params,
            dry_run=not live_requested,
            policy_engine=self.policy_engine,
        )

        ts = _utc_now_iso()
        verified_live_placed = bool(
            live_requested
            and exec_res.allowed
            and not exec_res.dry_run
            and exec_res.status == "placed"
        )
        next_thread_status = "EXECUTED" if verified_live_placed else "CONSENSUS_APPROVED"
        outcome_status = "executed" if verified_live_placed else exec_res.status

        exec_audit = {
            "status": outcome_status,
            "connector_status": exec_res.status,
            "allowed": exec_res.allowed,
            "dry_run": exec_res.dry_run,
            "live_requested": live_requested,
            "agentic_allowed": agentic_allowed,
            "revision_id": revision_id,
            "order_params": order_params,
            "review_response": exec_res.review_response,
            "place_response": exec_res.place_response,
            "error": exec_res.error,
            "recorded_at": ts,
        }
        if exec_res.dry_run and exec_res.allowed:
            exec_audit["dry_run_audit"] = {
                "status": exec_res.status,
                "order_params": order_params,
                "review_response": exec_res.review_response,
                "recorded_at": ts,
            }

        self.store.update_thread_status(
            thread_id,
            next_thread_status,
            policy_audit=policy_audit,
            execution_audit=exec_audit,
        )
        return AutoExecutionOutcome(
            thread_id=thread_id,
            revision_id=revision_id,
            memo_kind=rev_memo_kind,
            symbol=intent.ticker,
            status=outcome_status,
            thread_status=next_thread_status,
            allowed=exec_res.allowed,
            dry_run=exec_res.dry_run,
            live_requested=live_requested,
            agentic_allowed=agentic_allowed,
            policy_audit=policy_audit,
            execution_audit=exec_audit,
            error=exec_res.error,
        )

    def execute_approved_threads(
        self,
        account_state: AccountState,
        *,
        account_snapshot: Mapping[str, Any] | None = None,
        limit: int = 50,
        trade_date: date | None = None,
    ) -> list[AutoExecutionOutcome]:
        """Run auto-execution across all ``CONSENSUS_APPROVED`` threads."""
        approved_threads = self.store.list_threads(
            status="CONSENSUS_APPROVED",
            limit=limit,
        )
        if not approved_threads:
            return []

        resolved_snapshot: Mapping[str, Any] | None = account_snapshot
        if resolved_snapshot is None and self.connector is not None:
            snap, snap_err = self._resolve_account_snapshot(None)
            if snap_err is None:
                resolved_snapshot = snap

        outcomes: list[AutoExecutionOutcome] = []
        running_account = account_state
        for thread in approved_threads:
            tid = thread["thread_id"]
            outcome = self.execute_thread(
                tid,
                running_account,
                account_snapshot=resolved_snapshot,
                trade_date=trade_date,
            )
            outcomes.append(outcome)
            if outcome.allowed and outcome.memo_kind == "trade_pick":
                detail = self.store.get_thread_detail(tid)
                latest_rev = self._select_latest_revision(detail) if detail else None
                if latest_rev is not None:
                    try:
                        intent = memo_to_order_intent(
                            latest_rev,
                            symbol=detail.get("symbol") if detail else outcome.symbol,
                            trade_date=trade_date,
                        )
                    except ValueError:
                        intent = None
                    if intent is not None and not intent.is_closing:
                        running_account = _advance_account_state(running_account, intent)

        return outcomes
