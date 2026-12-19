"""Strategy scorer for Live and Experimental strategies.

Scores strategies from journal/fills.csv (sample size, win rate, average win,
average loss, expectancy) and applies the 10-trade promotion/demotion rules
from docs/trading-policy.md.
"""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence


MIN_PROMOTION_SAMPLE = 10
_PNL_RE = re.compile(r"P&L\s*([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)


class PromotionDecision(str, Enum):
    INSUFFICIENT_SAMPLE = "insufficient_sample"
    PROMOTE_TO_LIVE = "promote_to_live"
    DEMOTE_TO_PAPER_OR_RETIRE = "demote_to_paper_or_retire"
    KEEP_LIVE = "keep_live"
    REVIEW_DEMOTION = "review_demotion"
    NO_ACTION = "no_action"


@dataclass(frozen=True)
class StrategyScore:
    """Performance metrics and promotion/demotion decision for a single strategy."""

    strategy_id: str
    status: str
    sample_size: int
    wins: int
    losses: int
    win_rate: float
    avg_win: float
    avg_loss: float
    total_pnl: float
    expectancy: float
    decision: PromotionDecision
    strategy_return_pct: float | None = None
    spy_return_pct: float | None = None


def _extract_pnl_from_note(note: str) -> float | None:
    match = _PNL_RE.search(note)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


class StrategyScorer:
    """Deterministic scorer for Live and Experimental strategies."""

    def score_from_files(
        self,
        fills_csv_path: str | Path,
        data_json_path: str | Path | None = None,
        spy_benchmarks: Mapping[str, tuple[float, float]] | None = None,
    ) -> dict[str, StrategyScore]:
        """Score strategies from journal/fills.csv and optional data.json register.

        Args:
            fills_csv_path: Path to journal/fills.csv.
            data_json_path: Optional path to data.json for strategy statuses.
            spy_benchmarks: Optional mapping of strategy_id -> (strategy_return_pct, spy_return_pct).
        """
        with open(fills_csv_path, "r", encoding="utf-8", newline="") as f:
            fills = list(csv.DictReader(f))

        statuses: dict[str, str] = {}
        if data_json_path is not None:
            with open(data_json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for s in data.get("strategies", []):
                sid = str(s.get("id", "")).strip()
                if sid:
                    statuses[sid] = str(s.get("status", "Unknown")).strip()

        return self.score_fills(fills, strategy_statuses=statuses, spy_benchmarks=spy_benchmarks)

    def score_fills(
        self,
        fills: Sequence[Mapping[str, Any]],
        strategy_statuses: Mapping[str, str] | None = None,
        spy_benchmarks: Mapping[str, tuple[float, float]] | None = None,
    ) -> dict[str, StrategyScore]:
        """Compute StrategyScore per strategy from fill records."""
        statuses = dict(strategy_statuses or {})
        benchmarks = dict(spy_benchmarks or {})

        # Track open buy cost basis per (strategy, ticker) for fallback P&L matching
        open_lots: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
        pnls_by_strategy: dict[str, list[float]] = defaultdict(list)

        for fill in fills:
            strategy = str(fill.get("strategy", "")).strip()
            if not strategy or strategy.lower() == "cash parking":
                continue

            ticker = str(fill.get("ticker", "")).strip().upper()
            side = str(fill.get("side", "")).strip().lower()
            note = str(fill.get("note", ""))

            try:
                qty = float(fill.get("quantity", 0.0))
                price = float(fill.get("price", 0.0))
            except (TypeError, ValueError):
                qty = 0.0
                price = 0.0

            if side == "buy":
                open_lots[(strategy, ticker)].append((qty, price))
            elif side == "sell":
                pnl = _extract_pnl_from_note(note)
                if pnl is None:
                    # Fallback: match against FIFO buy lot if available
                    lots = open_lots.get((strategy, ticker))
                    if lots:
                        buy_qty, buy_price = lots.pop(0)
                        matched_qty = min(qty, buy_qty)
                        pnl = (price - buy_price) * matched_qty
                if pnl is not None:
                    pnls_by_strategy[strategy].append(pnl)

        all_strategy_ids = set(pnls_by_strategy.keys())
        # Include Live/Experimental strategies from register even if 0 fills so far
        for sid, st in statuses.items():
            if st.lower() in ("live", "experimental"):
                all_strategy_ids.add(sid)

        results: dict[str, StrategyScore] = {}
        for sid in sorted(all_strategy_ids):
            pnls = pnls_by_strategy.get(sid, [])
            status = statuses.get(sid, "Unknown")
            bench = benchmarks.get(sid)
            strat_ret = bench[0] if bench is not None else None
            spy_ret = bench[1] if bench is not None else None
            results[sid] = self.evaluate_strategy(
                strategy_id=sid,
                status=status,
                trade_pnls=pnls,
                strategy_return_pct=strat_ret,
                spy_return_pct=spy_ret,
            )
        return results

    def evaluate_strategy(
        self,
        strategy_id: str,
        status: str,
        trade_pnls: Sequence[float],
        strategy_return_pct: float | None = None,
        spy_return_pct: float | None = None,
    ) -> StrategyScore:
        """Compute metrics and 10-trade promotion/demotion decision for one strategy."""
        n = len(trade_pnls)
        wins_list = [p for p in trade_pnls if p > 0]
        losses_list = [p for p in trade_pnls if p <= 0]

        wins = len(wins_list)
        losses = len(losses_list)
        win_rate = (wins / n) if n > 0 else 0.0
        avg_win = (sum(wins_list) / wins) if wins > 0 else 0.0
        avg_loss = (sum(losses_list) / losses) if losses > 0 else 0.0
        total_pnl = sum(trade_pnls)
        expectancy = (total_pnl / n) if n > 0 else 0.0

        decision = self._decide(
            status=status,
            sample_size=n,
            expectancy=expectancy,
            strategy_return_pct=strategy_return_pct,
            spy_return_pct=spy_return_pct,
        )

        return StrategyScore(
            strategy_id=strategy_id,
            status=status,
            sample_size=n,
            wins=wins,
            losses=losses,
            win_rate=win_rate,
            avg_win=avg_win,
            avg_loss=avg_loss,
            total_pnl=total_pnl,
            expectancy=expectancy,
            decision=decision,
            strategy_return_pct=strategy_return_pct,
            spy_return_pct=spy_return_pct,
        )

    def _decide(
        self,
        status: str,
        sample_size: int,
        expectancy: float,
        strategy_return_pct: float | None,
        spy_return_pct: float | None,
    ) -> PromotionDecision:
        norm_status = status.strip().lower()
        if norm_status == "experimental":
            if sample_size < MIN_PROMOTION_SAMPLE:
                return PromotionDecision.INSUFFICIENT_SAMPLE
            if expectancy <= 0:
                return PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE
            # docs/trading-policy.md requires beating SPY over the same windows;
            # missing benchmarks are treated as failing the bar
            if strategy_return_pct is None or spy_return_pct is None:
                return PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE
            if strategy_return_pct <= spy_return_pct:
                return PromotionDecision.DEMOTE_TO_PAPER_OR_RETIRE
            return PromotionDecision.PROMOTE_TO_LIVE

        if norm_status == "live":
            if sample_size >= MIN_PROMOTION_SAMPLE and expectancy <= 0:
                return PromotionDecision.REVIEW_DEMOTION
            return PromotionDecision.KEEP_LIVE

        return PromotionDecision.NO_ACTION
