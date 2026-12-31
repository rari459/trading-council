"""Unit tests for Trading Council v3 IC memo models, parsers, prompts & consensus."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from src.deliberation import resolve_max_rounds as pkg_resolve_max_rounds
from src.deliberation.ic_models import (
    DEFAULT_MAX_ROUNDS,
    MAX_VERSION_NUM,
    MIN_VERSION_NUM,
    InvestmentMemo,
    RedTeamReply,
    RoundEvaluation,
    build_origination_prompt,
    build_red_team_prompt,
    build_revision_prompt,
    evaluate_round_consensus,
    parse_investment_memo,
    parse_red_team_reply,
    required_ic_approvals,
    resolve_max_rounds,
)
from src.deliberation.providers import JSONExtractionError
from src.desks.registry import DeskRegistry


def _sample_trade_pick_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "memo_kind": "trade_pick",
        "version_num": 1,
        "desk_id": "macro_catalyst",
        "title": "NVDA post-earnings momentum breakout",
        "symbol": "nvda",
        "thesis": "Datacenter demand beats consensus with clean technical breakout.",
        "evidence": [
            "Q4 datacenter revenue grew 78% YoY",
            "Gross margin held above 73%",
        ],
        "trade_params": {
            "action": "BUY",
            "asset_type": "stock",
            "entry_price": 125.5,
            "stop_price": 118.0,
            "target_price": 144.0,
            "quantity": 10,
            "risk_usd": 75.0,
        },
        "bear_case": "Export restriction headlines could compress multiple by 15%.",
        "citations": [
            {
                "source": "sec_10k",
                "ref": "0001045810-25-000023",
                "claim": "Datacenter segment revenue grew 78% YoY",
            }
        ],
        "changes_summary": None,
    }
    base.update(overrides)
    return base


def _sample_strategy_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "memo_kind": "strategy",
        "version_num": 1,
        "desk_id": "strategy_designer",
        "title": "Post-Earnings Drift Liquid Large-Cap Playbook",
        "symbol": None,
        "thesis": "Liquid S&P 500 beat-and-raise names exhibit 10-day positive drift.",
        "evidence": {
            "sample_size": 140,
            "hit_rate": 0.61,
            "avg_r_multiple": 1.45,
        },
        "trade_params": {
            "rules": [
                "EPS surprise > 5% and guidance raised",
                "Average daily volume > 5M shares",
            ],
            "universe": ["SPY constituents excluding banned tickers"],
            "entry_signal": "Close above earnings-day VWAP on T+1",
            "exit_signal": "1.5x ATR trailing stop or T+10 time exit",
            "risk_budget_usd": 120.0,
        },
        "bear_case": "High-VIX macro selloffs erase idiosyncratic post-earnings drift.",
        "citations": [
            {
                "source": "robinhood_earnings_results",
                "ref": "scan:sp500_q4",
                "claim": "61% win rate across 140 beat-and-raise events",
            }
        ],
    }
    base.update(overrides)
    return base


def _sample_reply_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "desk_id": "risk_red_team",
        "verdict": "REVISE",
        "confidence": 0.82,
        "rationale": "Stop placement sits inside normal 1-day ATR noise ahead of CPI.",
        "gaps": [
            "What is the 14-day ATR relative to the $7.50 stop width?",
            "How does NVDA correlate with existing semiconductor exposure?",
        ],
        "citations": [
            {
                "source": "robinhood_historicals",
                "ref": "NVDA:14d_atr",
                "claim": "14-day ATR is $6.90, leaving minimal cushion before stop.",
            }
        ],
    }
    base.update(overrides)
    return base


class TestInvestmentMemoParsingAndValidation:
    def test_parse_trade_pick_memo_fenced_and_normalized(self) -> None:
        raw = (
            "Here is the v1 memo:\n"
            f"```json\n{json.dumps(_sample_trade_pick_dict())}\n```\n"
            "End of memo."
        )
        memo = parse_investment_memo(raw, desk_id="macro-catalyst", version_num=1)
        assert isinstance(memo, InvestmentMemo)
        assert memo.memo_kind == "trade_pick"
        assert memo.version_num == 1
        assert memo.desk_id == "macro_catalyst"
        assert memo.symbol == "NVDA"
        assert memo.trade_params["action"] == "buy"
        assert memo.trade_params["asset_type"] == "stock"
        assert memo.trade_params["entry_price"] == 125.5
        assert memo.changes_summary is None
        assert memo.to_dict()["symbol"] == "NVDA"

    def test_parse_trade_pick_allows_quantity_only_or_risk_usd_only(self) -> None:
        params_qty_only = dict(_sample_trade_pick_dict()["trade_params"])
        del params_qty_only["risk_usd"]
        m1 = parse_investment_memo(
            json.dumps(_sample_trade_pick_dict(trade_params=params_qty_only)),
            desk_id="quant_technicals",
        )
        assert m1.trade_params["quantity"] == 10.0

        params_risk_only = dict(_sample_trade_pick_dict()["trade_params"])
        del params_risk_only["quantity"]
        m2 = parse_investment_memo(
            json.dumps(_sample_trade_pick_dict(trade_params=params_risk_only)),
            desk_id="quant_technicals",
        )
        assert m2.trade_params["risk_usd"] == 75.0

    def test_parse_strategy_memo_optional_symbol_and_dict_evidence(self) -> None:
        wrapped = json.dumps({"memo": _sample_strategy_dict(symbol="")})
        memo = parse_investment_memo(wrapped, desk_id="strategy_designer", version_num=1)
        assert memo.memo_kind == "strategy"
        assert memo.symbol is None
        assert isinstance(memo.evidence, dict)
        assert memo.trade_params["risk_budget_usd"] == 120.0

        with_sym = parse_investment_memo(
            json.dumps(_sample_strategy_dict(symbol=" smh ")),
            desk_id="strategy_designer",
        )
        assert with_sym.symbol == "SMH"

    def test_v2_and_v3_require_changes_summary(self) -> None:
        with pytest.raises(ValueError, match="changes_summary"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(changes_summary=None)),
                desk_id="macro_catalyst",
                version_num=2,
            )

        v2 = parse_investment_memo(
            json.dumps(
                _sample_trade_pick_dict(
                    changes_summary="Widened stop to 1.5x ATR and cut quantity to 6."
                )
            ),
            desk_id="macro_catalyst",
            version_num=2,
        )
        assert v2.version_num == 2
        assert "1.5x ATR" in (v2.changes_summary or "")

    def test_strict_validation_errors(self) -> None:
        with pytest.raises(ValueError, match="memo_kind"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(memo_kind="newsletter")),
                desk_id="macro_catalyst",
            )

        with pytest.raises(ValueError, match="version_num"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict()),
                desk_id="macro_catalyst",
                version_num=MAX_VERSION_NUM + 1,
            )

        with pytest.raises(ValueError, match="symbol"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(symbol=None)),
                desk_id="macro_catalyst",
            )

        # Missing both quantity and risk_usd
        bad_params = dict(_sample_trade_pick_dict()["trade_params"])
        del bad_params["quantity"]
        del bad_params["risk_usd"]
        with pytest.raises(ValueError, match="quantity.*risk_usd"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(trade_params=bad_params)),
                desk_id="macro_catalyst",
            )

        # Invalid trade action
        bad_action = dict(_sample_trade_pick_dict()["trade_params"], action="yolo")
        with pytest.raises(ValueError, match="action"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(trade_params=bad_action)),
                desk_id="macro_catalyst",
            )

        # Strategy missing required trade_params fields
        bad_strat_params = dict(_sample_strategy_dict()["trade_params"])
        del bad_strat_params["exit_signal"]
        with pytest.raises(ValueError, match="exit_signal"):
            parse_investment_memo(
                json.dumps(_sample_strategy_dict(trade_params=bad_strat_params)),
                desk_id="strategy_designer",
            )

        # Empty evidence
        with pytest.raises(ValueError, match="evidence"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(evidence=[])),
                desk_id="macro_catalyst",
            )

        # Malformed citations
        with pytest.raises(ValueError, match="citations"):
            parse_investment_memo(
                json.dumps(_sample_trade_pick_dict(citations=["not-a-dict"])),
                desk_id="macro_catalyst",
            )

        # Non-object JSON or empty string
        with pytest.raises(ValueError, match="JSON object"):
            parse_investment_memo("[]", desk_id="macro_catalyst")
        with pytest.raises(JSONExtractionError):
            parse_investment_memo("   ", desk_id="macro_catalyst")

    def test_anti_spoofing_desk_id_enforcement_on_memo(self) -> None:
        spoofed = json.dumps(_sample_trade_pick_dict(desk_id="risk_red_team", version_num=3))
        memo = parse_investment_memo(spoofed, desk_id="macro_catalyst", version_num=1)
        assert memo.desk_id == "macro_catalyst"
        assert memo.version_num == 1

        with pytest.raises(ValueError, match="Spoofed desk_id"):
            parse_investment_memo(
                spoofed,
                desk_id="macro_catalyst",
                version_num=1,
                reject_spoofed_desk_id=True,
            )

    def test_parse_investment_memo_tolerates_null_citations(self) -> None:
        raw = json.dumps(_sample_trade_pick_dict(citations=None))
        memo = parse_investment_memo(raw, desk_id="macro_catalyst", version_num=1)
        assert memo.citations == []


class TestRedTeamReplyParsingAndValidation:
    def test_parse_red_team_reply_valid_verdicts(self) -> None:
        revise = parse_red_team_reply(
            json.dumps(_sample_reply_dict(verdict=" revise ")),
            desk_id="risk_red_team",
        )
        assert revise.desk_id == "risk_red_team"
        assert revise.verdict == "REVISE"
        assert revise.confidence == 0.82
        assert len(revise.gaps) == 2
        assert len(revise.citations) == 1

        approve = parse_red_team_reply(
            json.dumps(
                {
                    "reply": {
                        "verdict": "approve",
                        "confidence": 0.9,
                        "rationale": "Thesis, stop, and balance-sheet checks all pass.",
                        "gaps": [],
                        "citations": [],
                    }
                }
            ),
            desk_id="fundamental_balance_sheet",
        )
        assert approve.verdict == "APPROVE"
        assert approve.desk_id == "fundamental_balance_sheet"
        assert approve.gaps == []

    def test_red_team_reply_strict_validation(self) -> None:
        # REVISE requires explicit gaps
        with pytest.raises(ValueError, match="gaps"):
            parse_red_team_reply(
                json.dumps(_sample_reply_dict(verdict="REVISE", gaps=[])),
                desk_id="risk_red_team",
            )

        # Confidence must be strictly within [0.0, 1.0]
        with pytest.raises(ValueError, match="confidence"):
            parse_red_team_reply(
                json.dumps(_sample_reply_dict(confidence=1.2)),
                desk_id="risk_red_team",
            )
        with pytest.raises(ValueError, match="confidence"):
            parse_red_team_reply(
                json.dumps(_sample_reply_dict(confidence=-0.05)),
                desk_id="risk_red_team",
            )
        with pytest.raises(ValueError, match="confidence"):
            parse_red_team_reply(
                json.dumps(_sample_reply_dict(confidence=True)),
                desk_id="risk_red_team",
            )

        # Invalid verdict
        with pytest.raises(ValueError, match="verdict"):
            parse_red_team_reply(
                json.dumps(_sample_reply_dict(verdict="ABSTAIN")),
                desk_id="risk_red_team",
            )

    def test_anti_spoofing_desk_id_enforcement_on_reply(self) -> None:
        spoofed = json.dumps(_sample_reply_dict(desk_id="macro_catalyst"))
        reply = parse_red_team_reply(spoofed, desk_id="risk_red_team")
        assert reply.desk_id == "risk_red_team"

        with pytest.raises(ValueError, match="Spoofed desk_id"):
            parse_red_team_reply(
                spoofed,
                desk_id="risk_red_team",
                reject_spoofed_desk_id=True,
            )

    def test_parse_red_team_reply_tolerates_null_citations(self) -> None:
        approve_raw = json.dumps(
            {
                "verdict": "APPROVE",
                "confidence": 0.88,
                "rationale": "Thesis and sizing are well-supported.",
                "gaps": None,
                "citations": None,
            }
        )
        approve = parse_red_team_reply(approve_raw, desk_id="fundamental_balance_sheet")
        assert approve.verdict == "APPROVE"
        assert approve.gaps == []
        assert approve.citations == []

        reject_raw = json.dumps(
            {
                "verdict": "REJECT",
                "confidence": 0.91,
                "rationale": "Risk/reward is unfavorable ahead of FOMC.",
                "citations": None,
            }
        )
        reject = parse_red_team_reply(reject_raw, desk_id="risk_red_team")
        assert reject.verdict == "REJECT"
        assert reject.citations == []


class TestConsensusStateMachine:
    def _reply(
        self,
        desk_id: str,
        verdict: str,
        *,
        gaps: list[str] | None = None,
    ) -> RedTeamReply:
        effective_gaps = gaps if gaps is not None else (["Need ATR check"] if verdict == "REVISE" else [])
        return RedTeamReply(
            desk_id=desk_id,
            verdict=verdict,  # type: ignore[arg-type]
            confidence=0.8,
            rationale=f"{desk_id} rationale for {verdict}",
            gaps=effective_gaps,
            citations=[],
        )

    def test_required_ic_approvals_threshold(self) -> None:
        assert required_ic_approvals(0) == 0
        assert required_ic_approvals(1) == 1
        assert required_ic_approvals(2) == 2
        assert required_ic_approvals(3) == 2
        assert required_ic_approvals(4) == 3
        assert required_ic_approvals(5) == 4
        assert required_ic_approvals(6) == 4

    def test_consensus_approved_at_two_thirds(self) -> None:
        replies = [
            self._reply("quant_technicals", "APPROVE"),
            self._reply("fundamental_balance_sheet", "APPROVE"),
            self._reply("risk_red_team", "REVISE", gaps=["Check sector beta"]),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro_catalyst", round_num=1
        )
        assert isinstance(ev, RoundEvaluation)
        assert ev.next_status == "CONSENSUS_APPROVED"
        assert ev.approvals == 2
        assert ev.revises == 1
        assert ev.rejects == 0
        assert ev.eligible_voters == 3
        assert ev.required_approvals == 2
        assert ev.open_gaps == []

    def test_in_revision_aggregates_and_deduplicates_gaps(self) -> None:
        replies = [
            self._reply("quant_technicals", "APPROVE"),
            self._reply(
                "fundamental_balance_sheet",
                "REVISE",
                gaps=["Verify FCF margin trend", "Check peer EV/EBITDA"],
            ),
            self._reply(
                "risk_red_team",
                "REVISE",
                gaps=["Check peer EV/EBITDA", "Quantify earnings gap risk"],
            ),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro_catalyst", round_num=1, max_rounds=3
        )
        assert ev.next_status == "IN_REVISION"
        assert ev.approvals == 1
        assert ev.revises == 2
        assert ev.rejects == 0
        assert ev.eligible_voters == 3
        assert ev.required_approvals == 2
        assert ev.open_gaps == [
            "Verify FCF margin trend",
            "Check peer EV/EBITDA",
            "Quantify earnings gap risk",
        ]

    def test_killed_on_reject_majority(self) -> None:
        replies = [
            self._reply("quant_technicals", "REJECT"),
            self._reply("fundamental_balance_sheet", "REJECT"),
            self._reply("risk_red_team", "REVISE", gaps=["Fix stop"]),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro_catalyst", round_num=1
        )
        assert ev.next_status == "KILLED"
        assert ev.rejects == 2
        assert ev.revises == 1

    def test_killed_on_max_rounds_without_consensus(self) -> None:
        replies = [
            self._reply("quant_technicals", "APPROVE"),
            self._reply("fundamental_balance_sheet", "REVISE", gaps=["Still unclear"]),
            self._reply("risk_red_team", "REVISE", gaps=["Stop too tight"]),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro_catalyst", round_num=3, max_rounds=3
        )
        assert ev.next_status == "KILLED"
        assert ev.approvals == 1
        assert ev.revises == 2
        assert ev.open_gaps == ["Still unclear", "Stop too tight"]

    def test_killed_when_no_consensus_and_no_revises(self) -> None:
        replies = [
            self._reply("quant_technicals", "APPROVE"),
            self._reply("fundamental_balance_sheet", "APPROVE"),
            self._reply("risk_red_team", "REJECT"),
            self._reply("options_structure", "REJECT"),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro_catalyst", round_num=1
        )
        assert ev.next_status == "KILLED"
        assert ev.approvals == 2
        assert ev.rejects == 2
        assert ev.revises == 0

    def test_self_vote_filtering_and_per_desk_deduplication(self) -> None:
        replies = [
            # Self-vote must be ignored
            self._reply("macro_catalyst", "APPROVE"),
            # Duplicate from quant_technicals: latest (REVISE) replaces earlier APPROVE
            self._reply("quant_technicals", "APPROVE"),
            self._reply("quant_technicals", "REVISE", gaps=["Tighten entry"]),
            self._reply("fundamental_balance_sheet", "APPROVE"),
            self._reply("risk_red_team", "REJECT"),
        ]
        ev = evaluate_round_consensus(
            replies, originating_desk="macro-catalyst", round_num=1
        )
        assert ev.eligible_voters == 3
        assert ev.approvals == 1
        assert ev.revises == 1
        assert ev.rejects == 1
        assert ev.next_status == "IN_REVISION"
        assert ev.open_gaps == ["Tighten entry"]

    def test_eligible_desks_fail_closed_and_zero_voters_killed(self) -> None:
        # Only 1 of 3 eligible peers replied APPROVE -> 1/3 < 2/3 -> KILLED (no revises)
        replies = [
            self._reply("quant_technicals", "APPROVE"),
            self._reply("uninvited_desk", "APPROVE"),
        ]
        ev = evaluate_round_consensus(
            replies,
            originating_desk="macro_catalyst",
            round_num=1,
            eligible_desks=[
                "macro_catalyst",
                "quant_technicals",
                "fundamental_balance_sheet",
                "risk_red_team",
            ],
        )
        assert ev.eligible_voters == 3
        assert ev.approvals == 1
        assert ev.required_approvals == 2
        assert ev.next_status == "KILLED"

        # Zero eligible voters cannot approve
        empty_ev = evaluate_round_consensus(
            [self._reply("macro_catalyst", "APPROVE")],
            originating_desk="macro_catalyst",
            round_num=1,
        )
        assert empty_ev.eligible_voters == 0
        assert empty_ev.next_status == "KILLED"


class TestPromptBuildersAndIsolation:
    def test_build_origination_prompt_includes_required_context(self) -> None:
        registry = DeskRegistry()
        desk = registry.get("macro_catalyst")
        prompt = build_origination_prompt(
            desk,
            portfolio_snapshot={"cash_usd": 1200.0, "positions": [{"symbol": "MSFT"}]},
            ic_memory=[{"lesson": "Avoid buying calls < 21 DTE before FOMC"}],
            research_packet={
                "symbol": "NVDA",
                "citations": [{"source": "sec_10k", "ref": "0001045810-25-000023"}],
            },
        )
        assert "macro_catalyst" in prompt
        assert "Macro & Catalyst Desk" in prompt
        assert "Avoid buying calls < 21 DTE before FOMC" in prompt
        assert "0001045810-25-000023" in prompt
        assert "1200.0" in prompt
        assert "trade_pick" in prompt
        assert "strategy" in prompt
        assert "GOOGL" in prompt

    def test_build_red_team_prompt_includes_memo_and_counter_research(self) -> None:
        registry = DeskRegistry()
        desk = registry.get("risk_red_team")
        memo = InvestmentMemo.from_dict(_sample_trade_pick_dict())
        prompt = build_red_team_prompt(
            desk,
            memo,
            counter_research_packet={
                "citations": [
                    {"source": "robinhood_historicals", "ref": "NVDA:vol_spike"}
                ],
                "warning": "Realized volatility jumped 35% this week",
            },
        )
        assert "risk_red_team" in prompt
        assert "NVDA post-earnings momentum breakout" in prompt
        assert "0001045810-25-000023" in prompt
        assert "NVDA:vol_spike" in prompt
        assert "Realized volatility jumped 35% this week" in prompt
        assert "gaps" in prompt

    def test_build_revision_prompt_includes_prior_memo_gaps_and_followup(self) -> None:
        registry = DeskRegistry()
        desk = registry.get("macro_catalyst")
        prior_memo = InvestmentMemo.from_dict(_sample_trade_pick_dict())
        revise_reply = RedTeamReply.from_dict(_sample_reply_dict())
        prompt = build_revision_prompt(
            desk,
            prior_memo,
            [revise_reply],
            followup_research_packet={
                "atr_14d": 6.9,
                "citations": [{"source": "robinhood_quotes", "ref": "NVDA:quote"}],
            },
        )
        assert "macro_catalyst" in prompt
        assert "v2" in prompt
        assert "What is the 14-day ATR relative to the $7.50 stop width?" in prompt
        assert "How does NVDA correlate with existing semiconductor exposure?" in prompt
        assert "NVDA:14d_atr" in prompt
        assert "NVDA:quote" in prompt
        assert "changes_summary" in prompt

    def test_build_revision_prompt_rejects_max_version_and_invalid_version_num(self) -> None:
        registry = DeskRegistry()
        desk = registry.get("macro_catalyst")
        revise_reply = RedTeamReply.from_dict(_sample_reply_dict())

        # v2 -> v3 is valid
        v2_memo = InvestmentMemo.from_dict(
            _sample_trade_pick_dict(version_num=2, changes_summary="Addressed v1 gaps.")
        )
        v3_prompt = build_revision_prompt(desk, v2_memo, [revise_reply], {})
        assert "v3" in v3_prompt

        # v9 -> v10 is valid
        v9_memo = InvestmentMemo.from_dict(
            _sample_trade_pick_dict(
                version_num=MAX_VERSION_NUM - 1,
                changes_summary="Addressed v8 gaps.",
            )
        )
        v10_prompt = build_revision_prompt(desk, v9_memo, [revise_reply], {})
        assert f"v{MAX_VERSION_NUM}" in v10_prompt

        # MAX_VERSION_NUM cannot be revised further
        max_memo = InvestmentMemo.from_dict(
            _sample_trade_pick_dict(
                version_num=MAX_VERSION_NUM,
                changes_summary=f"Final v{MAX_VERSION_NUM} revision.",
            )
        )
        with pytest.raises(ValueError, match="version_num"):
            build_revision_prompt(desk, max_memo, [revise_reply], {})

        # Raw dict with version_num=MAX_VERSION_NUM, bool, or out-of-range fails fast
        with pytest.raises(ValueError, match="version_num"):
            build_revision_prompt(
                desk,
                _sample_trade_pick_dict(
                    version_num=MAX_VERSION_NUM,
                    changes_summary=f"Final v{MAX_VERSION_NUM}.",
                ),
                [revise_reply],
                {},
            )
        with pytest.raises(ValueError, match="version_num"):
            build_revision_prompt(
                desk,
                _sample_trade_pick_dict(version_num=True),
                [revise_reply],
                {},
            )
        with pytest.raises(ValueError, match="version_num"):
            build_revision_prompt(
                desk,
                _sample_trade_pick_dict(version_num=0),
                [revise_reply],
                {},
            )

    def test_zero_neuros_imports_in_ic_models(self) -> None:
        src_path = Path(__file__).resolve().parents[1] / "src" / "deliberation" / "ic_models.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros")
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("neuros")


class TestMaxRoundsAndVersionLimits:
    def test_constants_and_package_reexport(self) -> None:
        assert MIN_VERSION_NUM == 1
        assert MAX_VERSION_NUM == 10
        assert DEFAULT_MAX_ROUNDS == 8
        assert pkg_resolve_max_rounds is resolve_max_rounds

    def test_memos_and_revisions_supported_through_v10(self) -> None:
        registry = DeskRegistry()
        desk = registry.get("macro_catalyst")
        revise_reply = RedTeamReply.from_dict(_sample_reply_dict())

        for ver in (4, 8, 9, 10):
            memo = parse_investment_memo(
                json.dumps(
                    _sample_trade_pick_dict(
                        version_num=ver,
                        changes_summary=f"Addressed round {ver - 1} peer gaps.",
                    )
                ),
                desk_id="macro_catalyst",
                version_num=ver,
            )
            assert memo.version_num == ver
            if ver < MAX_VERSION_NUM:
                prompt = build_revision_prompt(desk, memo, [revise_reply], {})
                assert f"v{ver + 1}" in prompt
            else:
                with pytest.raises(ValueError, match="version_num"):
                    build_revision_prompt(desk, memo, [revise_reply], {})

        with pytest.raises(ValueError, match="version_num"):
            InvestmentMemo.from_dict(
                _sample_trade_pick_dict(
                    version_num=11,
                    changes_summary="Beyond max version.",
                )
            )

    def test_resolve_max_rounds_env_defaults_and_clamping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Unset, blank, or non-integer -> DEFAULT_MAX_ROUNDS (8)
        assert resolve_max_rounds(env={}) == DEFAULT_MAX_ROUNDS
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": ""}) == DEFAULT_MAX_ROUNDS
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "   "}) == DEFAULT_MAX_ROUNDS
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "abc"}) == DEFAULT_MAX_ROUNDS
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "3.5"}) == DEFAULT_MAX_ROUNDS
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "true"}) == DEFAULT_MAX_ROUNDS

        # Valid integer in range
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "5"}) == 5
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": " 1 "}) == 1
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "10"}) == 10

        # Below min -> clamped to 1
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "0"}) == 1
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "-3"}) == 1

        # Above max -> clamped to 10
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "15"}) == 10
        assert resolve_max_rounds(env={"TRADING_COUNCIL_MAX_ROUNDS": "99"}) == 10

        # Reads os.environ when env is None
        monkeypatch.setenv("TRADING_COUNCIL_MAX_ROUNDS", "6")
        assert resolve_max_rounds() == 6
        monkeypatch.delenv("TRADING_COUNCIL_MAX_ROUNDS", raising=False)
        assert resolve_max_rounds() == DEFAULT_MAX_ROUNDS

    def test_resolve_max_rounds_explicit_validation(self) -> None:
        assert resolve_max_rounds(1, env={"TRADING_COUNCIL_MAX_ROUNDS": "9"}) == 1
        assert resolve_max_rounds(8, env={"TRADING_COUNCIL_MAX_ROUNDS": "2"}) == 8
        assert resolve_max_rounds(10, env={"TRADING_COUNCIL_MAX_ROUNDS": "2"}) == 10

        for bad in (0, -1, MAX_VERSION_NUM + 1, True, False, "5", 3.5):
            with pytest.raises(ValueError, match="max_rounds"):
                resolve_max_rounds(bad)  # type: ignore[arg-type]
