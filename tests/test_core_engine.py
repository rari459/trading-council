"""Comprehensive test suite for Trading Council core engine (src/)."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest

from src.policy import (
    AccountState,
    InstrumentType,
    KillSwitchLevel,
    OrderIntent,
    PolicyEngine,
    Sleeve,
    WashSaleRecord,
    _normalize_ticker,
)
from src.reconciler import Reconciler, validate_ops_checkpoint
from src.scorer import PromotionDecision, StrategyScorer

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Architecture constraint: ZERO imports from neuros
# ---------------------------------------------------------------------------


def test_zero_neuros_imports_in_src() -> None:
    src_dir = REPO_ROOT / "src"
    py_files = list(src_dir.rglob("*.py"))
    assert len(py_files) >= 4
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), f"{path} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("neuros"), f"{path} imports from {mod}"


# ---------------------------------------------------------------------------
# PolicyEngine tests
# ---------------------------------------------------------------------------


class TestPolicyEngine:
    def setup_method(self) -> None:
        self.engine = PolicyEngine()
        self.healthy_account = AccountState(
            equity_usd=1000.0,
            open_active_risk_usd=100.0,
            open_active_positions=2,
            open_experimental_value_usd=100.0,
            new_trades_this_week=3,
            day_trades_last_5_trading_days=1,
        )

    def test_valid_active_stock_order(self) -> None:
        order = OrderIntent(
            ticker="NVO",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            instrument=InstrumentType.STOCK,
            notional_usd=165.50,
            risk_usd=12.0,
            trade_date=date(2026, 12, 9),
        )
        decision = self.engine.evaluate(order, self.healthy_account)
        assert decision.allowed is True
        assert decision.kill_switch_level == KillSwitchLevel.NORMAL
        assert decision.size_multiplier == 1.0
        assert decision.violations == ()

    @pytest.mark.parametrize("ticker", [
        "GOOGL", "GOOG", "googl", "goog",
        "GOOGL 270115C00200000",   # spaced OCC
        "GOOGL270115C00200000",    # compact OCC (no spaces)
        "GOOG270115P00180000",     # compact OCC put
    ])
    def test_googl_goog_ban(self, ticker: str) -> None:
        order = OrderIntent(
            ticker=ticker,
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=100.0,
            risk_usd=10.0,
        )
        decision = self.engine.evaluate(order, self.healthy_account)
        assert decision.allowed is False
        assert "banned_ticker" in decision.violation_rules

    def test_account_wide_active_risk_cap_400(self) -> None:
        acct = AccountState(equity_usd=1000.0, open_active_risk_usd=380.0)
        order = OrderIntent(
            ticker="AAPL",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=150.0,
            risk_usd=25.0,
        )
        decision = self.engine.evaluate(order, acct)
        assert decision.allowed is False
        assert "account_active_risk_cap" in decision.violation_rules

    def test_active_per_position_caps(self) -> None:
        # Exceeds $200 stock and $40 risk
        order = OrderIntent(
            ticker="MSFT",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=250.0,
            risk_usd=45.0,
        )
        decision = self.engine.evaluate(order, self.healthy_account)
        assert decision.allowed is False
        assert "active_stock_cap" in decision.violation_rules
        assert "active_risk_cap" in decision.violation_rules

        # Active option exceeds $100 premium
        opt = OrderIntent(
            ticker="SPY",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            instrument=InstrumentType.LONG_OPTION,
            notional_usd=120.0,
            risk_usd=120.0,
            open_interest=500,
            bid_price=1.18,
            ask_price=1.22,
            dte=45,
        )
        opt_dec = self.engine.evaluate(opt, self.healthy_account)
        assert opt_dec.allowed is False
        assert "active_option_premium_cap" in opt_dec.violation_rules

    def test_long_term_caps(self) -> None:
        # $175 cap on $1000 account
        order = OrderIntent(
            ticker="LLY",
            side="buy",
            sleeve=Sleeve.LONG_TERM,
            notional_usd=180.0,
        )
        dec = self.engine.evaluate(order, self.healthy_account)
        assert dec.allowed is False
        assert "long_term_position_cap" in dec.violation_rules

        # 25% cap binds on $600 account (even before half-size, 25% of 600 = 150, half-size = 75)
        small_acct = AccountState(equity_usd=600.0)
        order2 = OrderIntent(
            ticker="LLY",
            side="buy",
            sleeve=Sleeve.LONG_TERM,
            notional_usd=80.0,
        )
        dec2 = self.engine.evaluate(order2, small_acct)
        assert dec2.allowed is False
        assert dec2.kill_switch_level == KillSwitchLevel.HALF_SIZE
        assert "long_term_position_cap" in dec2.violation_rules

    def test_experimental_caps(self) -> None:
        order = OrderIntent(
            ticker="XLE",
            side="buy",
            sleeve=Sleeve.EXPERIMENTAL,
            notional_usd=110.0,
            risk_usd=25.0,
        )
        dec = self.engine.evaluate(order, self.healthy_account)
        assert dec.allowed is False
        assert "experimental_stock_cap" in dec.violation_rules
        assert "experimental_risk_cap" in dec.violation_rules

        # Total experimental > 40% of account
        acct = AccountState(equity_usd=1000.0, open_experimental_value_usd=350.0)
        order2 = OrderIntent(
            ticker="XLV",
            side="buy",
            sleeve=Sleeve.EXPERIMENTAL,
            notional_usd=80.0,
            risk_usd=5.0,
        )
        dec2 = self.engine.evaluate(order2, acct)
        assert dec2.allowed is False
        assert "experimental_sleeve_cap" in dec2.violation_rules

    def test_weekly_trade_limit_and_pdt_rule(self) -> None:
        acct = AccountState(
            equity_usd=1000.0,
            new_trades_this_week=15,
            day_trades_last_5_trading_days=3,
        )
        order = OrderIntent(
            ticker="QQQ",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=100.0,
            risk_usd=5.0,
            is_day_trade=True,
        )
        dec = self.engine.evaluate(order, acct)
        assert dec.allowed is False
        assert "weekly_trade_limit" in dec.violation_rules
        assert "pdt_day_trade_limit" in dec.violation_rules

    def test_kill_switch_half_size_and_stop(self) -> None:
        # At $750 -> half-size: active stock cap becomes $100, risk cap becomes $20
        half_acct = AccountState(equity_usd=750.0)
        too_big = OrderIntent(
            ticker="NVDA",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=120.0,
            risk_usd=25.0,
        )
        dec = self.engine.evaluate(too_big, half_acct)
        assert dec.allowed is False
        assert dec.kill_switch_level == KillSwitchLevel.HALF_SIZE
        assert dec.size_multiplier == 0.5
        assert "active_stock_cap" in dec.violation_rules
        assert "active_risk_cap" in dec.violation_rules

        ok_half = OrderIntent(
            ticker="NVDA",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=100.0,
            risk_usd=20.0,
        )
        assert self.engine.evaluate(ok_half, half_acct).allowed is True

        # At $500 -> stop new trades, but closing exits are allowed
        stop_acct = AccountState(equity_usd=500.0)
        new_entry = OrderIntent(
            ticker="NVDA",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            notional_usd=50.0,
            risk_usd=5.0,
        )
        stop_dec = self.engine.evaluate(new_entry, stop_acct)
        assert stop_dec.allowed is False
        assert stop_dec.kill_switch_level == KillSwitchLevel.STOP_NEW_TRADES
        assert "kill_switch_stop" in stop_dec.violation_rules

        exit_order = OrderIntent(
            ticker="NVDA",
            side="sell",
            sleeve=Sleeve.ACTIVE,
            notional_usd=50.0,
            is_closing=True,
        )
        assert self.engine.evaluate(exit_order, stop_acct).allowed is True

    def test_30_day_cross_account_wash_sale(self) -> None:
        acct = AccountState(
            equity_usd=1000.0,
            recent_loss_sales=(
                WashSaleRecord(
                    ticker="META",
                    sale_date=date(2026, 11, 16),
                    account="AI-informed",
                    realized_loss_usd=-9.06,
                ),
            ),
        )
        # Within 30 days -> blocked
        blocked = OrderIntent(
            ticker="META",
            side="buy",
            sleeve=Sleeve.LONG_TERM,
            notional_usd=80.0,
            trade_date=date(2026, 12, 10),
        )
        dec = self.engine.evaluate(blocked, acct)
        assert dec.allowed is False
        assert "wash_sale_30d" in dec.violation_rules

        # After 30 days -> allowed
        allowed = OrderIntent(
            ticker="META",
            side="buy",
            sleeve=Sleeve.LONG_TERM,
            notional_usd=80.0,
            trade_date=date(2026, 12, 17),
        )
        assert self.engine.evaluate(allowed, acct).allowed is True

    def test_compact_occ_symbol_normalization(self) -> None:
        assert _normalize_ticker("GOOGL270115C00200000") == "GOOGL"
        assert _normalize_ticker("GOOG270115P00180000") == "GOOG"
        assert _normalize_ticker("SPY261219C00500000") == "SPY"
        assert _normalize_ticker("AAPL261219C00200000") == "AAPL"
        # Spaced OCC still works
        assert _normalize_ticker("GOOGL 270115C00200000") == "GOOGL"
        # Plain ticker unchanged
        assert _normalize_ticker("NVO") == "NVO"

    @pytest.mark.parametrize("instrument", [
        InstrumentType.SHORT_OPTION,
        InstrumentType.SHORT_STOCK,
    ])
    def test_naked_short_requires_is_covered(self, instrument: InstrumentType) -> None:
        # Naked short (is_covered=False) must be blocked
        naked = OrderIntent(
            ticker="AAPL",
            side="sell",
            sleeve=Sleeve.ACTIVE,
            instrument=instrument,
            notional_usd=50.0,
            risk_usd=5.0,
        )
        dec = self.engine.evaluate(naked, self.healthy_account)
        assert dec.allowed is False
        assert "naked_short_banned" in dec.violation_rules

        # Covered short (is_covered=True) is not blocked by this rule
        covered = OrderIntent(
            ticker="AAPL",
            side="sell",
            sleeve=Sleeve.ACTIVE,
            instrument=instrument,
            notional_usd=50.0,
            risk_usd=5.0,
            is_covered=True,
        )
        covered_dec = self.engine.evaluate(covered, self.healthy_account)
        assert "naked_short_banned" not in covered_dec.violation_rules

        # Closing a short position is exempt regardless of is_covered
        closing = OrderIntent(
            ticker="AAPL",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            instrument=instrument,
            notional_usd=50.0,
            is_closing=True,
        )
        assert "naked_short_banned" not in self.engine.evaluate(closing, self.healthy_account).violation_rules

    def test_options_liquidity_and_21_dte(self) -> None:
        bad_opt = OrderIntent(
            ticker="SPY",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            instrument=InstrumentType.LONG_OPTION,
            notional_usd=80.0,
            risk_usd=80.0,
            open_interest=50,
            bid_price=0.90,
            ask_price=1.10,  # 20% spread
            dte=14,
        )
        dec = self.engine.evaluate(bad_opt, self.healthy_account)
        assert dec.allowed is False
        assert "option_open_interest" in dec.violation_rules
        assert "option_spread" in dec.violation_rules
        assert "long_option_min_dte" in dec.violation_rules

        good_opt = OrderIntent(
            ticker="SPY",
            side="buy",
            sleeve=Sleeve.ACTIVE,
            instrument=InstrumentType.LONG_OPTION,
            notional_usd=80.0,
            risk_usd=80.0,
            open_interest=250,
            bid_price=0.98,
            ask_price=1.02,  # 4% spread
            dte=45,
        )
        assert self.engine.evaluate(good_opt, self.healthy_account).allowed is True


# ---------------------------------------------------------------------------
# Reconciler & OPS v1 validator tests
# ---------------------------------------------------------------------------


class TestReconciler:
    def test_reconcile_real_repo_files(self) -> None:
        reconciler = Reconciler()
        report = reconciler.reconcile_files(
            REPO_ROOT / "data.json",
            REPO_ROOT / "journal" / "fills.csv",
            REPO_ROOT / "journal" / "review-log.csv",
        )
        assert report.clean is True
        assert report.fills_checked == 10
        assert report.positions_checked == 9
        assert report.review_open_count > 0
        assert report.review_verified_count > 0

    def test_reconcile_detects_missing_closed_and_bad_review_status(self) -> None:
        reconciler = Reconciler()
        data = {"positions": [], "closed": [], "trades": []}
        fills = [
            {"date": "2026-12-15", "ticker": "ACN", "side": "sell", "strategy": "S5"},
        ]
        reviews = [{"status": "bogus_status"}]
        report = reconciler.reconcile(data, fills, reviews)
        assert report.clean is False
        cats = {d.category for d in report.discrepancies}
        assert "missing_closed_trade" in cats
        assert "invalid_review_status" in cats

    def test_validate_ops_checkpoint_valid_signed(self) -> None:
        line = (
            "[Claude] OPS v1 | agent=Claude | phase=reconciliation | "
            "slot=2026-12-18T10:31:00-08:00 | attempt=1 | status=PASS | "
            "evidence=issue#19,data.json | blocker=none | next=none — Claude"
        )
        res = validate_ops_checkpoint(line, require_signature=True)
        assert res.valid is True
        assert res.checkpoint is not None
        assert res.checkpoint.agent == "Claude"
        assert res.checkpoint.phase == "reconciliation"
        assert res.checkpoint.attempt == 1
        assert res.checkpoint.signed is True

    def test_validate_ops_checkpoint_invalid_cases(self) -> None:
        bad = (
            "[ChatGPT] OPS v1 | agent=Claude | phase=invalid_phase | "
            "slot=not-a-date | attempt=0 | status=MAYBE | "
            "evidence=ok | blocker=none | next=none — Claude"
        )
        res = validate_ops_checkpoint(bad)
        assert res.valid is False
        assert len(res.errors) >= 4


# ---------------------------------------------------------------------------
# StrategyScorer tests
# ---------------------------------------------------------------------------


class TestStrategyScorer:
    def test_score_real_fills_and_register(self) -> None:
        scorer = StrategyScorer()
        scores = scorer.score_from_files(
            REPO_ROOT / "journal" / "fills.csv",
            REPO_ROOT / "data.json",
        )
        # S5 has 4 closed sells in journal/fills.csv: -2.51, +4.72, -8.37, +0.86
        assert "S5" in scores
        s5 = scores["S5"]
        assert s5.sample_size == 4
        assert s5.wins == 2
        assert s5.losses == 2
        assert s5.win_rate == pytest.approx(0.5)
        assert s5.avg_win == pytest.approx((4.72 + 0.86) / 2)
        assert s5.avg_loss == pytest.approx((-2.51 - 8.37) / 2)
        assert s5.total_pnl == pytest.approx(-5.30)
        assert s5.expectancy == pytest.approx(-5.30 / 4)

    def test_10_trade_promotion_and_demotion_rules(self) -> None:
        scorer = StrategyScorer()

        # < 10 trades -> insufficient sample
        under = scorer.evaluate_strategy("S9", "Experimental", [2.0] * 9)
        assert under.decision == PromotionDecision.INSUFFICIENT_SAMPLE

        # >= 10 trades, positive expectancy, beats SPY -> promote to Live
        promote = scorer.evaluate_strategy(
            "S9", "Experimental", [3.0] * 6 + [-1.0] * 4,
            strategy_return_pct=14.0, spy_return_pct=5.0,
        )
        assert promote.sample_size == 10
        assert promote.expectancy > 0
        assert promote.decision == PromotionDecision.PROMOTE_TO_LIVE

        # >= 10 trades, positive expectancy, loses to SPY -> demote
        loses_spy = scorer.evaluate_strategy(
            "S9", "Experimental", [1.0] * 10,
            strategy_return_pct=2.0, spy_return_pct=5.0,
        )
        assert loses_spy.decision == PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE

        # >= 10 trades, negative expectancy -> demote
        demote = scorer.evaluate_strategy("S5", "Experimental", [-2.0] * 6 + [1.0] * 4)
        assert demote.expectancy < 0
        assert demote.decision == PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE

        # Live strategy with >= 10 trades and negative expectancy -> review demotion
        live_review = scorer.evaluate_strategy("S1", "Live", [-1.0] * 10)
        assert live_review.decision == PromotionDecision.REVIEW_DEMOTION

    def test_promote_requires_spy_benchmark(self) -> None:
        scorer = StrategyScorer()
        # Positive expectancy but no SPY benchmarks -> must NOT promote
        no_bench = scorer.evaluate_strategy("S9", "Experimental", [3.0] * 6 + [-1.0] * 4)
        assert no_bench.decision == PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE

        # Positive expectancy, only strategy return provided (spy_return_pct=None) -> no promote
        only_strat = scorer.evaluate_strategy(
            "S9", "Experimental", [3.0] * 6 + [-1.0] * 4,
            strategy_return_pct=12.0, spy_return_pct=None,
        )
        assert only_strat.decision == PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE

        # Positive expectancy, beats SPY -> promote allowed
        beats_spy = scorer.evaluate_strategy(
            "S9", "Experimental", [3.0] * 6 + [-1.0] * 4,
            strategy_return_pct=12.0, spy_return_pct=5.0,
        )
        assert beats_spy.decision == PromotionDecision.PROMOTE_TO_LIVE
