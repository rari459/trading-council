"""Deterministic policy engine enforcing Trading Council protected-core hard limits.

Implements all hard limits from COUNCIL.md and docs/trading-policy.md:
- GOOGL / GOOG ban (shares and options)
- Account-wide open active risk cap ($400)
- Per-position caps for Active, Long-term, and Experimental sleeves
- Weekly trade cap (15 new trades/week) & PDT rule (<=3 day trades in 5 trading days)
- Kill switch ($750 halves new sizes, $500 stops new entries; exits always permitted)
- 30-day cross-account wash-sale check
- Options liquidity filter (open interest >= 100, bid-ask spread < 10% of mid)
- 21-DTE long option check (never open/hold long options with < 21 DTE)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Iterable, Sequence


BANNED_TICKERS = frozenset({"GOOGL", "GOOG"})

# Compact OCC option symbol: 1–6 uppercase letters, 6-digit date, C/P, 8-digit strike
# e.g. GOOGL270115C00200000 or GOOG270115P00180000
_OCC_COMPACT_RE = re.compile(r"^([A-Z]{1,6})\d{6}[CP]\d{8}$")

MAX_ACCOUNT_ACTIVE_RISK_USD = 400.0
ACTIVE_MAX_RISK_USD = 40.0
ACTIVE_MAX_STOCK_USD = 200.0
ACTIVE_MAX_OPTION_PREMIUM_USD = 100.0
ACTIVE_MAX_OPEN_POSITIONS = 6

LONG_TERM_MAX_POSITION_USD = 175.0
LONG_TERM_MAX_ACCOUNT_PCT = 0.25

EXPERIMENTAL_MAX_RISK_USD = 20.0
EXPERIMENTAL_MAX_STOCK_USD = 100.0
EXPERIMENTAL_MAX_OPTION_PREMIUM_USD = 50.0
EXPERIMENTAL_MAX_ACCOUNT_PCT = 0.40

MAX_NEW_TRADES_PER_WEEK = 15
MAX_DAY_TRADES_IN_5_DAYS = 3

KILL_SWITCH_HALF_SIZE_USD = 750.0
KILL_SWITCH_STOP_TRADING_USD = 500.0

WASH_SALE_WINDOW_DAYS = 30

MIN_OPTION_OPEN_INTEREST = 100
MAX_OPTION_SPREAD_PCT = 0.10
MIN_LONG_OPTION_DTE = 21


class Sleeve(str, Enum):
    ACTIVE = "active"
    LONG_TERM = "long_term"
    EXPERIMENTAL = "experimental"


class InstrumentType(str, Enum):
    STOCK = "stock"
    LONG_OPTION = "long_option"
    DEBIT_SPREAD = "debit_spread"
    CREDIT_SPREAD = "credit_spread"
    SHORT_OPTION = "short_option"
    SHORT_STOCK = "short_stock"


class KillSwitchLevel(str, Enum):
    NORMAL = "normal"
    HALF_SIZE = "half_size"
    STOP_NEW_TRADES = "stop_new_trades"


@dataclass(frozen=True)
class WashSaleRecord:
    """A realized loss sale in either the Agentic or AI-informed account."""

    ticker: str
    sale_date: date
    account: str
    realized_loss_usd: float  # negative value (or any < 0 indicates a loss)


@dataclass(frozen=True)
class AccountState:
    """Snapshot of the agentic account state used for pre-trade policy checks."""

    equity_usd: float
    open_active_risk_usd: float = 0.0
    open_active_positions: int = 0
    open_experimental_value_usd: float = 0.0
    new_trades_this_week: int = 0
    day_trades_last_5_trading_days: int = 0
    recent_loss_sales: Sequence[WashSaleRecord] = field(default_factory=tuple)


@dataclass(frozen=True)
class OrderIntent:
    """Proposed order to be evaluated against protected-core hard limits."""

    ticker: str
    side: str  # "buy" or "sell"
    sleeve: Sleeve
    instrument: InstrumentType = InstrumentType.STOCK
    notional_usd: float = 0.0
    risk_usd: float = 0.0
    is_closing: bool = False
    is_day_trade: bool = False
    trade_date: date | None = None
    # True when SHORT_OPTION is cash-secured or SHORT_STOCK is fully covered (owns shares)
    is_covered: bool = False
    # Options-specific fields
    open_interest: int | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    dte: int | None = None


@dataclass(frozen=True)
class PolicyViolation:
    """A single hard-limit rule violation."""

    rule: str
    message: str


@dataclass(frozen=True)
class PolicyDecision:
    """Deterministic result of evaluating an OrderIntent."""

    allowed: bool
    kill_switch_level: KillSwitchLevel
    size_multiplier: float
    violations: tuple[PolicyViolation, ...] = field(default_factory=tuple)

    @property
    def violation_rules(self) -> tuple[str, ...]:
        return tuple(v.rule for v in self.violations)


def _normalize_ticker(ticker: str) -> str:
    """Extract uppercase base symbol (handles whitespace, spaced OCC, and compact OCC symbols)."""
    cleaned = ticker.strip().upper()
    # Space-delimited OCC: "GOOGL 270115C00200000" -> "GOOGL"
    if " " in cleaned:
        cleaned = cleaned.split()[0]
    # Compact OCC without spaces: "GOOGL270115C00200000" -> "GOOGL"
    m = _OCC_COMPACT_RE.match(cleaned)
    if m:
        cleaned = m.group(1)
    return cleaned


class PolicyEngine:
    """Stateless, deterministic evaluator for Trading Council hard limits."""

    def get_kill_switch_level(self, equity_usd: float) -> KillSwitchLevel:
        if equity_usd <= KILL_SWITCH_STOP_TRADING_USD:
            return KillSwitchLevel.STOP_NEW_TRADES
        if equity_usd <= KILL_SWITCH_HALF_SIZE_USD:
            return KillSwitchLevel.HALF_SIZE
        return KillSwitchLevel.NORMAL

    def evaluate(self, order: OrderIntent, account: AccountState) -> PolicyDecision:
        """Evaluate an order against all protected-core hard limits."""
        violations: list[PolicyViolation] = []
        kill_level = self.get_kill_switch_level(account.equity_usd)
        size_mult = 0.5 if kill_level == KillSwitchLevel.HALF_SIZE else (
            0.0 if kill_level == KillSwitchLevel.STOP_NEW_TRADES else 1.0
        )

        symbol = _normalize_ticker(order.ticker)

        # 1. GOOGL / GOOG ban (applies to all orders, shares and options)
        if symbol in BANNED_TICKERS:
            violations.append(
                PolicyViolation(
                    rule="banned_ticker",
                    message=f"{symbol} is banned under protected-core rules (no GOOGL or GOOG).",
                )
            )

        # Closing / exit orders are exempt from entry caps and kill-switch halt,
        # though we still check PDT if the exit would create a 4th day trade.
        if order.is_closing:
            if (
                order.is_day_trade
                and account.day_trades_last_5_trading_days + 1 > MAX_DAY_TRADES_IN_5_DAYS
            ):
                violations.append(
                    PolicyViolation(
                        rule="pdt_day_trade_limit",
                        message=(
                            f"Day trade would exceed PDT limit of {MAX_DAY_TRADES_IN_5_DAYS} "
                            f"in 5 trading days (current: {account.day_trades_last_5_trading_days})."
                        ),
                    )
                )
            return PolicyDecision(
                allowed=len(violations) == 0,
                kill_switch_level=kill_level,
                size_multiplier=size_mult,
                violations=tuple(violations),
            )

        # 2. Cash-only / no-borrowing: naked SHORT_OPTION and SHORT_STOCK are banned
        # (COUNCIL.md #2). Caller must set is_covered=True for cash-secured puts or
        # covered calls/covered short stock; spreads and closing exits are exempt.
        _NAKED_SHORT_INSTRUMENTS = (InstrumentType.SHORT_OPTION, InstrumentType.SHORT_STOCK)
        if order.instrument in _NAKED_SHORT_INSTRUMENTS and not order.is_covered:
            violations.append(
                PolicyViolation(
                    rule="naked_short_banned",
                    message=(
                        f"{order.instrument.value} requires is_covered=True "
                        f"(cash-secured or covered per COUNCIL.md #2)."
                    ),
                )
            )

        # 3. Kill switch: <= $500 stops all new trades
        if kill_level == KillSwitchLevel.STOP_NEW_TRADES:
            violations.append(
                PolicyViolation(
                    rule="kill_switch_stop",
                    message=(
                        f"Account equity ${account.equity_usd:.2f} <= "
                        f"${KILL_SWITCH_STOP_TRADING_USD:.2f} kill switch; new trades halted."
                    ),
                )
            )

        # 4. Weekly trade cap (15 new trades / week)
        if account.new_trades_this_week + 1 > MAX_NEW_TRADES_PER_WEEK:
            violations.append(
                PolicyViolation(
                    rule="weekly_trade_limit",
                    message=(
                        f"New trade would exceed weekly cap of {MAX_NEW_TRADES_PER_WEEK} "
                        f"(current: {account.new_trades_this_week})."
                    ),
                )
            )

        # 5. PDT rule (<= 3 day trades in 5 trading days)
        if (
            order.is_day_trade
            and account.day_trades_last_5_trading_days + 1 > MAX_DAY_TRADES_IN_5_DAYS
        ):
            violations.append(
                PolicyViolation(
                    rule="pdt_day_trade_limit",
                    message=(
                        f"Day trade would exceed PDT limit of {MAX_DAY_TRADES_IN_5_DAYS} "
                        f"in 5 trading days (current: {account.day_trades_last_5_trading_days})."
                    ),
                )
            )

        # 6. Per-position and sleeve caps (halved when kill_level == HALF_SIZE)
        effective_mult = 0.5 if kill_level == KillSwitchLevel.HALF_SIZE else 1.0
        is_option = order.instrument != InstrumentType.STOCK

        if order.sleeve == Sleeve.ACTIVE:
            if account.open_active_positions + 1 > ACTIVE_MAX_OPEN_POSITIONS:
                violations.append(
                    PolicyViolation(
                        rule="active_max_positions",
                        message=(
                            f"Open active positions would exceed max {ACTIVE_MAX_OPEN_POSITIONS} "
                            f"(current: {account.open_active_positions})."
                        ),
                    )
                )
            if is_option:
                max_prem = ACTIVE_MAX_OPTION_PREMIUM_USD * effective_mult
                if order.notional_usd > max_prem:
                    violations.append(
                        PolicyViolation(
                            rule="active_option_premium_cap",
                            message=(
                                f"Active option premium ${order.notional_usd:.2f} exceeds "
                                f"cap ${max_prem:.2f}."
                            ),
                        )
                    )
            else:
                max_stock = ACTIVE_MAX_STOCK_USD * effective_mult
                max_risk = ACTIVE_MAX_RISK_USD * effective_mult
                if order.notional_usd > max_stock:
                    violations.append(
                        PolicyViolation(
                            rule="active_stock_cap",
                            message=(
                                f"Active stock notional ${order.notional_usd:.2f} exceeds "
                                f"cap ${max_stock:.2f}."
                            ),
                        )
                    )
                if order.risk_usd > max_risk:
                    violations.append(
                        PolicyViolation(
                            rule="active_risk_cap",
                            message=(
                                f"Active position risk ${order.risk_usd:.2f} exceeds "
                                f"cap ${max_risk:.2f}."
                            ),
                        )
                    )

        elif order.sleeve == Sleeve.LONG_TERM:
            max_lt_dollar = LONG_TERM_MAX_POSITION_USD * effective_mult
            max_lt_pct_dollar = account.equity_usd * LONG_TERM_MAX_ACCOUNT_PCT * effective_mult
            effective_lt_cap = min(max_lt_dollar, max_lt_pct_dollar)
            if order.notional_usd > effective_lt_cap:
                violations.append(
                    PolicyViolation(
                        rule="long_term_position_cap",
                        message=(
                            f"Long-term position ${order.notional_usd:.2f} exceeds cap "
                            f"${effective_lt_cap:.2f} (min of ${max_lt_dollar:.2f} and "
                            f"{LONG_TERM_MAX_ACCOUNT_PCT * effective_mult * 100:.1f}% of equity)."
                        ),
                    )
                )

        elif order.sleeve == Sleeve.EXPERIMENTAL:
            if is_option:
                max_prem = EXPERIMENTAL_MAX_OPTION_PREMIUM_USD * effective_mult
                if order.notional_usd > max_prem:
                    violations.append(
                        PolicyViolation(
                            rule="experimental_option_premium_cap",
                            message=(
                                f"Experimental option premium ${order.notional_usd:.2f} exceeds "
                                f"cap ${max_prem:.2f}."
                            ),
                        )
                    )
            else:
                max_stock = EXPERIMENTAL_MAX_STOCK_USD * effective_mult
                max_risk = EXPERIMENTAL_MAX_RISK_USD * effective_mult
                if order.notional_usd > max_stock:
                    violations.append(
                        PolicyViolation(
                            rule="experimental_stock_cap",
                            message=(
                                f"Experimental stock notional ${order.notional_usd:.2f} exceeds "
                                f"cap ${max_stock:.2f}."
                            ),
                        )
                    )
                if order.risk_usd > max_risk:
                    violations.append(
                        PolicyViolation(
                            rule="experimental_risk_cap",
                            message=(
                                f"Experimental position risk ${order.risk_usd:.2f} exceeds "
                                f"cap ${max_risk:.2f}."
                            ),
                        )
                    )
            max_exp_total = account.equity_usd * EXPERIMENTAL_MAX_ACCOUNT_PCT
            if account.open_experimental_value_usd + order.notional_usd > max_exp_total:
                violations.append(
                    PolicyViolation(
                        rule="experimental_sleeve_cap",
                        message=(
                            f"Total experimental exposure "
                            f"${account.open_experimental_value_usd + order.notional_usd:.2f} "
                            f"exceeds 40% of account (${max_exp_total:.2f})."
                        ),
                    )
                )

        # 7. Account-wide open active risk cap ($400) for Active and Experimental sleeves
        if order.sleeve in (Sleeve.ACTIVE, Sleeve.EXPERIMENTAL):
            projected_risk = account.open_active_risk_usd + order.risk_usd
            if projected_risk > MAX_ACCOUNT_ACTIVE_RISK_USD:
                violations.append(
                    PolicyViolation(
                        rule="account_active_risk_cap",
                        message=(
                            f"Projected account-wide open active risk ${projected_risk:.2f} "
                            f"exceeds hard limit ${MAX_ACCOUNT_ACTIVE_RISK_USD:.2f}."
                        ),
                    )
                )

        # 8. 30-day cross-account wash-sale check (on buys)
        if order.side.strip().lower() == "buy" and order.trade_date is not None:
            wash_violations = self._check_wash_sale(
                symbol, order.trade_date, account.recent_loss_sales
            )
            violations.extend(wash_violations)

        # 9. Options liquidity & 21-DTE checks
        if is_option:
            if order.open_interest is None or order.open_interest < MIN_OPTION_OPEN_INTEREST:
                violations.append(
                    PolicyViolation(
                        rule="option_open_interest",
                        message=(
                            f"Option open interest ({order.open_interest}) must be >= "
                            f"{MIN_OPTION_OPEN_INTEREST}."
                        ),
                    )
                )
            if order.bid_price is None or order.ask_price is None:
                violations.append(
                    PolicyViolation(
                        rule="option_spread",
                        message="Option bid and ask prices are required for liquidity check.",
                    )
                )
            else:
                mid = (order.bid_price + order.ask_price) / 2.0
                if mid <= 0 or order.ask_price < order.bid_price:
                    violations.append(
                        PolicyViolation(
                            rule="option_spread",
                            message=(
                                f"Invalid option quotes: bid={order.bid_price}, ask={order.ask_price}."
                            ),
                        )
                    )
                else:
                    spread_pct = (order.ask_price - order.bid_price) / mid
                    if spread_pct >= MAX_OPTION_SPREAD_PCT:
                        violations.append(
                            PolicyViolation(
                                rule="option_spread",
                                message=(
                                    f"Option bid-ask spread {spread_pct * 100:.2f}% is >= "
                                    f"{MAX_OPTION_SPREAD_PCT * 100:.0f}% of mid."
                                ),
                            )
                        )

        if order.instrument == InstrumentType.LONG_OPTION:
            if order.dte is None or order.dte < MIN_LONG_OPTION_DTE:
                violations.append(
                    PolicyViolation(
                        rule="long_option_min_dte",
                        message=(
                            f"Long option DTE ({order.dte}) must be >= {MIN_LONG_OPTION_DTE} days."
                        ),
                    )
                )

        return PolicyDecision(
            allowed=len(violations) == 0,
            kill_switch_level=kill_level,
            size_multiplier=size_mult,
            violations=tuple(violations),
        )

    def _check_wash_sale(
        self,
        symbol: str,
        trade_date: date,
        recent_loss_sales: Iterable[WashSaleRecord],
    ) -> list[PolicyViolation]:
        found: list[PolicyViolation] = []
        for rec in recent_loss_sales:
            if rec.realized_loss_usd >= 0:
                continue
            if _normalize_ticker(rec.ticker) != symbol:
                continue
            days_elapsed = abs((trade_date - rec.sale_date).days)
            if days_elapsed <= WASH_SALE_WINDOW_DAYS:
                found.append(
                    PolicyViolation(
                        rule="wash_sale_30d",
                        message=(
                            f"Wash-sale conflict: {symbol} sold at a loss "
                            f"(${rec.realized_loss_usd:.2f}) in {rec.account} on "
                            f"{rec.sale_date.isoformat()} ({days_elapsed} days from "
                            f"{trade_date.isoformat()}, within {WASH_SALE_WINDOW_DAYS}-day window)."
                        ),
                    )
                )
        return found
