"""Unit tests for src/deliberation/engine.py (3-round deliberation & PolicyEngine gate)."""

from __future__ import annotations

import ast
import json
import subprocess
import threading
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pytest

from src.council_store import CouncilStore
from src.deliberation.engine import (
    DeliberationEngine,
    SessionResult,
    proposal_to_order_intent,
    required_consensus_approvals,
)
from src.deliberation.providers import (
    CLIProviderRunner,
    CritiqueVote,
    ProviderCallResult,
    SUPPORTED_PROVIDERS,
    TradeProposal,
)
from src.policy import (
    AccountState,
    InstrumentType,
    PolicyEngine,
    Sleeve,
    WashSaleRecord,
)


# ---------------------------------------------------------------------------
# Helpers & Mock Provider
# ---------------------------------------------------------------------------


def _make_proposal(
    agent_name: str,
    ticker: str = "NVDA",
    *,
    side: str = "buy",
    sleeve: str = "active",
    instrument: str = "stock",
    notional_usd: float = 150.0,
    risk_usd: float = 20.0,
    entry_price: float = 125.0,
    stop_price: float = 118.0,
    target_price: float = 140.0,
    horizon: str = "5-10 trading days",
    thesis: str = "Momentum breakout with tight stop",
    dte: int | None = None,
    open_interest: int | None = None,
    bid_price: float | None = None,
    ask_price: float | None = None,
    is_closing: bool = False,
    is_covered: bool = False,
) -> TradeProposal:
    return TradeProposal(
        agent_name=agent_name,
        ticker=ticker,
        side=side,
        sleeve=sleeve,
        instrument=instrument,
        thesis=thesis,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        notional_usd=notional_usd,
        risk_usd=risk_usd,
        horizon=horizon,
        dte=dte,
        open_interest=open_interest,
        bid_price=bid_price,
        ask_price=ask_price,
        is_closing=is_closing,
        is_covered=is_covered,
    )


def _healthy_account(**overrides: Any) -> AccountState:
    defaults: dict[str, Any] = {
        "equity_usd": 1000.0,
        "open_active_risk_usd": 80.0,
        "open_active_positions": 1,
        "open_experimental_value_usd": 50.0,
        "new_trades_this_week": 2,
        "day_trades_last_5_trading_days": 0,
    }
    defaults.update(overrides)
    return AccountState(**defaults)


class MockCouncilProviders:
    """Deterministic in-memory provider double for DeliberationEngine tests."""

    def __init__(
        self,
        *,
        pitches: Mapping[str, list[TradeProposal] | Exception | str] | None = None,
        vote_fn: Callable[[str, Mapping[str, TradeProposal]], list[CritiqueVote]] | None = None,
        critique_errors: Mapping[str, Exception | str] | None = None,
        providers: tuple[str, ...] = SUPPORTED_PROVIDERS,
        pitch_barrier: threading.Barrier | None = None,
        critique_barrier: threading.Barrier | None = None,
    ) -> None:
        self.providers = providers
        self._pitches = dict(pitches or {})
        self._vote_fn = vote_fn
        self._critique_errors = dict(critique_errors or {})
        self._pitch_barrier = pitch_barrier
        self._critique_barrier = critique_barrier

    def run_pitch(
        self,
        agent_name: str,
        snapshot: Mapping[str, Any],
        *,
        max_proposals: int = 3,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        if self._pitch_barrier is not None:
            self._pitch_barrier.wait(timeout=5.0)
        entry = self._pitches.get(agent_name, [])
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, str):
            return ProviderCallResult(
                agent_name=agent_name,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=entry,
                duration_ms=5.0,
            )
        return ProviderCallResult(
            agent_name=agent_name,
            ok=True,
            parsed_payload=list(entry)[:max_proposals],
            raw_output=json.dumps([p.to_dict() for p in entry]),
            error=None,
            duration_ms=5.0,
        )

    def run_critique(
        self,
        voter_agent: str,
        proposals: Sequence[TradeProposal | Mapping[str, Any]]
        | Mapping[str, TradeProposal | Mapping[str, Any]],
        *,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        if self._critique_barrier is not None:
            self._critique_barrier.wait(timeout=5.0)
        if voter_agent in self._critique_errors:
            err = self._critique_errors[voter_agent]
            if isinstance(err, Exception):
                raise err
            return ProviderCallResult(
                agent_name=voter_agent,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=err,
                duration_ms=5.0,
            )
        assert isinstance(proposals, Mapping)
        peer_map: dict[str, TradeProposal] = {
            pid: prop
            for pid, prop in proposals.items()
            if isinstance(prop, TradeProposal) and prop.agent_name != voter_agent
        }
        if self._vote_fn is not None:
            votes = self._vote_fn(voter_agent, peer_map)
        else:
            votes = [
                CritiqueVote(
                    proposal_id=pid,
                    voter_agent=voter_agent,
                    verdict="APPROVE",
                    confidence=0.8,
                    critique=f"{voter_agent} checked stop and catalyst on {prop.ticker}",
                    rationale="Risk/reward is favorable",
                )
                for pid, prop in peer_map.items()
            ]
        return ProviderCallResult(
            agent_name=voter_agent,
            ok=True,
            parsed_payload=votes,
            raw_output=json.dumps([v.to_dict() for v in votes]),
            error=None,
            duration_ms=5.0,
        )


def _new_store() -> CouncilStore:
    store = CouncilStore(":memory:")
    store.init_schema()
    return store


# ---------------------------------------------------------------------------
# Domain Isolation & Helpers
# ---------------------------------------------------------------------------


def test_zero_neuros_imports_in_engine() -> None:
    path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "deliberation"
        / "engine.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("neuros")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("neuros")


def test_required_consensus_approvals_math() -> None:
    assert required_consensus_approvals(3) == 2
    assert required_consensus_approvals(2) == 2
    assert required_consensus_approvals(1) == 1
    with pytest.raises(ValueError):
        required_consensus_approvals(0)


# ---------------------------------------------------------------------------
# 1. Full 3-round flow & SQLite persistence + parallel execution
# ---------------------------------------------------------------------------


def test_full_three_round_flow_persists_all_artifacts_in_parallel() -> None:
    store = _new_store()
    pitch_barrier = threading.Barrier(3)
    critique_barrier = threading.Barrier(3)

    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0)],
            "codex": [_make_proposal("codex", "MSFT", notional_usd=140.0, risk_usd=18.0)],
            "claude": [_make_proposal("claude", "AMD", notional_usd=120.0, risk_usd=15.0)],
        },
        pitch_barrier=pitch_barrier,
        critique_barrier=critique_barrier,
    )

    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0, "positions": []},
        account_state=_healthy_account(),
        run_date="2026-12-30",
        trigger_source="scheduled_morning",
    )

    assert isinstance(result, SessionResult)
    assert result.status == "completed"
    assert result.run_date == "2026-12-30"
    assert result.trigger_source == "scheduled_morning"
    assert result.provider_errors == {}
    assert len(result.outcomes) == 3
    assert len(result.approved_outcomes) == 3
    assert len(result.consensus_rejected_outcomes) == 0
    assert len(result.policy_blocked_outcomes) == 0

    for outcome in result.outcomes:
        assert outcome.consensus_approvals == 3
        assert outcome.consensus_total == 3
        assert outcome.consensus_passed is True
        assert outcome.approved_for_execution is True
        assert outcome.policy_decision is not None
        assert outcome.policy_decision.allowed is True
        assert len(outcome.critiques) == 2

    # Verify full persistence via CouncilStore.get_session_detail
    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    assert detail["status"] == "completed"
    assert detail["completed_at"] is not None
    assert "policy_allowed=3" in detail["summary"]
    assert len(detail["proposals"]) == 3

    for prop in detail["proposals"]:
        assert len(prop["critiques"]) == 2
        assert len(prop["votes"]) == 2
        # Peer voters must not include the proposal author
        voters = {v["voter_agent"] for v in prop["votes"]}
        assert prop["agent_name"] not in voters
        assert len(voters) == 2
        verdict = prop["policy_verdict"]
        assert verdict is not None
        assert verdict["allowed"] is True
        assert verdict["consensus_approvals"] == 3
        assert verdict["consensus_total"] == 3
        assert verdict["violations"] == []


# ---------------------------------------------------------------------------
# 2. Consensus rule: 2/3 APPROVE advances; 1/3 APPROVE rejected before execution
# ---------------------------------------------------------------------------


def test_consensus_two_thirds_advances_and_one_third_rejected() -> None:
    store = _new_store()

    def vote_fn(voter: str, peer_map: Mapping[str, TradeProposal]) -> list[CritiqueVote]:
        votes: list[CritiqueVote] = []
        for pid, prop in peer_map.items():
            if prop.ticker == "NVDA":
                # gemini proposed NVDA: codex approves, claude rejects -> 2/3 APPROVE
                verdict = "APPROVE" if voter == "codex" else "REJECT"
            elif prop.ticker == "TSLA":
                # codex proposed TSLA: gemini rejects, claude revises -> 1/3 APPROVE
                verdict = "REJECT" if voter == "gemini" else "REVISE"
            else:
                verdict = "APPROVE"
            votes.append(
                CritiqueVote(
                    proposal_id=pid,
                    voter_agent=voter,
                    verdict=verdict,
                    confidence=0.75,
                    critique=f"{voter} red-team on {prop.ticker}",
                    rationale=f"{voter} voted {verdict}",
                )
            )
        return votes

    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0)],
            "codex": [_make_proposal("codex", "TSLA", notional_usd=150.0, risk_usd=20.0)],
            "claude": [],
        },
        vote_fn=vote_fn,
    )

    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    by_ticker = {o.proposal.ticker: o for o in result.outcomes}

    # NVDA: 2/3 -> passes consensus & PolicyEngine
    nvda = by_ticker["NVDA"]
    assert nvda.consensus_approvals == 2
    assert nvda.consensus_total == 3
    assert nvda.consensus_passed is True
    assert nvda.policy_decision is not None
    assert nvda.policy_decision.allowed is True
    assert nvda.approved_for_execution is True

    # TSLA: 1/3 -> rejected before execution (no PolicyEngine execution pass)
    tsla = by_ticker["TSLA"]
    assert tsla.consensus_approvals == 1
    assert tsla.consensus_total == 3
    assert tsla.consensus_passed is False
    assert tsla.order_intent is None
    assert tsla.policy_decision is None
    assert tsla.approved_for_execution is False

    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    detail_by_ticker = {p["ticker"]: p for p in detail["proposals"]}
    assert detail_by_ticker["NVDA"]["policy_verdict"]["allowed"] is True
    assert detail_by_ticker["NVDA"]["policy_verdict"]["consensus_approvals"] == 2
    assert detail_by_ticker["TSLA"]["policy_verdict"]["allowed"] is False
    assert detail_by_ticker["TSLA"]["policy_verdict"]["consensus_approvals"] == 1
    assert detail_by_ticker["TSLA"]["policy_verdict"]["violations"][0]["rule"] == "consensus_not_reached"


def test_self_votes_and_duplicate_peer_votes_cannot_inflate_consensus() -> None:
    store = _new_store()

    def vote_fn(voter: str, peer_map: Mapping[str, TradeProposal]) -> list[CritiqueVote]:
        # Even if a buggy/malicious provider emits duplicate APPROVE votes or unknown IDs,
        # the engine deduplicates by (proposal_id, voter) and ignores unknown/self proposals.
        votes: list[CritiqueVote] = []
        for pid in peer_map:
            votes.append(
                CritiqueVote(
                    proposal_id=pid,
                    voter_agent=voter,
                    verdict="REJECT",
                    confidence=0.9,
                    critique="First vote is REJECT",
                    rationale="Weak thesis",
                )
            )
            votes.append(
                CritiqueVote(
                    proposal_id=pid,
                    voter_agent=voter,
                    verdict="APPROVE",
                    confidence=0.99,
                    critique="Duplicate vote attempting override",
                    rationale="Should be ignored",
                )
            )
        votes.append(
            CritiqueVote(
                proposal_id="nonexistent-proposal-id",
                voter_agent=voter,
                verdict="APPROVE",
                confidence=1.0,
                critique="Unknown proposal",
                rationale="Should be ignored",
            )
        )
        return votes

    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "AMD")],
            "codex": [],
            "claude": [],
        },
        vote_fn=vote_fn,
    )
    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert len(result.outcomes) == 1
    outcome = result.outcomes[0]
    assert outcome.consensus_approvals == 1
    assert outcome.consensus_passed is False
    assert outcome.approved_for_execution is False
    assert len(outcome.critiques) == 2


# ---------------------------------------------------------------------------
# 3. PolicyEngine gate blocks unanimously approved violations
# ---------------------------------------------------------------------------


def test_policy_gate_blocks_unanimous_banned_ticker_googl() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "GOOGL", notional_usd=150.0, risk_usd=20.0)],
            "codex": [],
            "claude": [],
        }
    )

    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert len(result.outcomes) == 1
    outcome = result.outcomes[0]
    assert outcome.consensus_approvals == 3
    assert outcome.consensus_passed is True
    assert outcome.approved_for_execution is False
    assert outcome.policy_decision is not None
    assert outcome.policy_decision.allowed is False
    assert "banned_ticker" in outcome.policy_decision.violation_rules
    assert len(result.policy_blocked_outcomes) == 1
    assert len(result.approved_outcomes) == 0

    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    pv = detail["proposals"][0]["policy_verdict"]
    assert pv["allowed"] is False
    assert pv["consensus_approvals"] == 3
    violation_rules = {v["rule"] for v in pv["violations"]}
    assert "banned_ticker" in violation_rules


def test_policy_gate_blocks_unanimous_over_risk_trade() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=180.0, risk_usd=450.0)],
            "codex": [],
            "claude": [],
        }
    )

    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(open_active_risk_usd=0.0),
        run_date="2026-12-30",
    )

    outcome = result.outcomes[0]
    assert outcome.consensus_approvals == 3
    assert outcome.consensus_passed is True
    assert outcome.approved_for_execution is False
    assert outcome.policy_decision is not None
    assert "account_active_risk_cap" in outcome.policy_decision.violation_rules
    assert "active_risk_cap" in outcome.policy_decision.violation_rules

    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    pv = detail["proposals"][0]["policy_verdict"]
    assert pv["allowed"] is False
    rules = {v["rule"] for v in pv["violations"]}
    assert "account_active_risk_cap" in rules


def test_policy_gate_enforces_hard_limits_options_wash_sale_and_kill_switch() -> None:
    store = _new_store()
    # Unanimously approved proposals hitting:
    # 1. Long option < 21 DTE + illiquid OI/spread
    # 2. Naked short option (is_covered=False)
    # 3. 30-day wash sale on AAPL
    providers = MockCouncilProviders(
        pitches={
            "gemini": [
                _make_proposal(
                    "gemini",
                    "SPY",
                    sleeve="active",
                    instrument="long_option",
                    notional_usd=80.0,
                    risk_usd=80.0,
                    dte=10,
                    open_interest=25,
                    bid_price=1.0,
                    ask_price=1.4,
                )
            ],
            "codex": [
                _make_proposal(
                    "codex",
                    "QQQ",
                    side="sell",
                    sleeve="active",
                    instrument="short_option",
                    notional_usd=80.0,
                    risk_usd=80.0,
                    open_interest=500,
                    bid_price=2.00,
                    ask_price=2.05,
                    is_covered=False,
                )
            ],
            "claude": [
                _make_proposal(
                    "claude",
                    "AAPL",
                    sleeve="active",
                    instrument="stock",
                    notional_usd=150.0,
                    risk_usd=20.0,
                )
            ],
        }
    )

    account = _healthy_account(
        recent_loss_sales=(
            WashSaleRecord(
                ticker="AAPL",
                sale_date=date(2026, 12, 15),
                account="agentic",
                realized_loss_usd=-18.50,
            ),
        )
    )
    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=account,
        run_date="2026-12-30",
    )

    by_ticker = {o.proposal.ticker: o for o in result.outcomes}
    assert not by_ticker["SPY"].approved_for_execution
    assert {"long_option_min_dte", "option_open_interest", "option_spread"} <= set(
        by_ticker["SPY"].policy_decision.violation_rules  # type: ignore[union-attr]
    )

    assert not by_ticker["QQQ"].approved_for_execution
    assert "naked_short_banned" in by_ticker["QQQ"].policy_decision.violation_rules  # type: ignore[union-attr]

    assert not by_ticker["AAPL"].approved_for_execution
    assert "wash_sale_30d" in by_ticker["AAPL"].policy_decision.violation_rules  # type: ignore[union-attr]

    # Kill-switch <= $500 blocks all new entries
    store2 = _new_store()
    providers2 = MockCouncilProviders(
        pitches={"gemini": [_make_proposal("gemini", "NVDA", notional_usd=50.0, risk_usd=10.0)]}
    )
    res_ks = DeliberationEngine(providers2, store2).run_session(
        snapshot={"equity_usd": 450.0},
        account_state=_healthy_account(equity_usd=450.0),
        run_date="2026-12-30",
    )
    assert not res_ks.outcomes[0].approved_for_execution
    assert "kill_switch_stop" in res_ks.outcomes[0].policy_decision.violation_rules  # type: ignore[union-attr]


def test_session_accumulates_projected_risk_across_approved_proposals() -> None:
    store = _new_store()
    # Account has $370 open active risk. Two unanimously approved $25-risk trades:
    # First pushes projected risk to $395 (allowed); second pushes to $420 (blocked).
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=25.0)],
            "codex": [_make_proposal("codex", "MSFT", notional_usd=150.0, risk_usd=25.0)],
            "claude": [],
        }
    )
    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(open_active_risk_usd=370.0),
        run_date="2026-12-30",
    )

    by_ticker = {o.proposal.ticker: o for o in result.outcomes}
    assert by_ticker["NVDA"].approved_for_execution is True
    assert by_ticker["MSFT"].approved_for_execution is False
    assert "account_active_risk_cap" in by_ticker["MSFT"].policy_decision.violation_rules  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 4. Graceful degradation when 1 of 3 providers errors
# ---------------------------------------------------------------------------


def test_graceful_degradation_when_one_provider_errors_in_round_1_and_2() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0)],
            "codex": [_make_proposal("codex", "MSFT", notional_usd=140.0, risk_usd=18.0)],
            "claude": RuntimeError("claude CLI timed out after 120s"),
        },
        critique_errors={"claude": "claude CLI timed out during Round 2"},
    )

    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert result.status == "partial"
    assert "claude" in result.provider_errors
    assert len(result.provider_errors["claude"]) == 2
    assert len(result.outcomes) == 2

    # Both NVDA (gemini + codex APPROVE = 2/3) and MSFT (codex + gemini APPROVE = 2/3) pass!
    assert len(result.approved_outcomes) == 2
    for outcome in result.outcomes:
        assert outcome.consensus_approvals == 2
        assert outcome.consensus_total == 3
        assert outcome.consensus_passed is True
        assert outcome.approved_for_execution is True

    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    assert detail["status"] == "partial"
    assert "provider_errors=[claude]" in detail["summary"]
    assert len(detail["proposals"]) == 2
    for prop in detail["proposals"]:
        assert len(prop["critiques"]) == 1
        assert len(prop["votes"]) == 1
        assert prop["policy_verdict"]["allowed"] is True
        assert prop["policy_verdict"]["consensus_approvals"] == 2


def test_all_providers_failing_marks_session_failed() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": "gemini failed",
            "codex": "codex failed",
            "claude": RuntimeError("claude crashed"),
        }
    )
    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert result.status == "failed"
    assert len(result.outcomes) == 0
    assert set(result.provider_errors.keys()) == {"gemini", "codex", "claude"}
    detail = store.get_session_detail(result.session_id)
    assert detail is not None
    assert detail["status"] == "failed"


# ---------------------------------------------------------------------------
# 5. End-to-end integration with real CLIProviderRunner (mocked command_executor)
# ---------------------------------------------------------------------------


def test_integration_with_cli_provider_runner_mocked_subprocess() -> None:
    store = _new_store()

    def fake_executor(
        cmd: Sequence[str],
        input_text: str | None,
        timeout_seconds: float,
    ) -> subprocess.CompletedProcess[str]:
        binary = cmd[0]
        prompt = input_text if input_text is not None else cmd[-1]
        is_round_2 = "Round 2 (Cross-Critique & Vote)" in prompt

        if not is_round_2:
            if binary == "gemini":
                payload = [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0).to_dict()]
            elif binary == "codex":
                payload = [_make_proposal("codex", "GOOGL", notional_usd=150.0, risk_usd=20.0).to_dict()]
            else:
                # Simulate claude CLI failing in Round 1
                return subprocess.CompletedProcess(
                    args=list(cmd), returncode=1, stdout="", stderr="rate limit exceeded"
                )
            return subprocess.CompletedProcess(
                args=list(cmd), returncode=0, stdout=json.dumps(payload), stderr=""
            )

        # Round 2: extract peer proposals JSON block from prompt
        marker = "Peer Proposals to Critique:\n```json\n"
        start = prompt.index(marker) + len(marker)
        end = prompt.index("\n```", start)
        peer_props = json.loads(prompt[start:end])
        votes = [
            {
                "proposal_id": p["proposal_id"],
                "voter_agent": binary,
                "verdict": "APPROVE",
                "confidence": 0.85,
                "critique": f"{binary} reviewed {p['ticker']}",
                "rationale": "Looks solid",
            }
            for p in peer_props
        ]
        return subprocess.CompletedProcess(
            args=list(cmd), returncode=0, stdout=json.dumps(votes), stderr=""
        )

    runner = CLIProviderRunner(command_executor=fake_executor)
    engine = DeliberationEngine(runner, store, policy_engine=PolicyEngine())
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0, "cash_usd": 600.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert result.status == "partial"
    assert "claude" in result.provider_errors
    by_ticker = {o.proposal.ticker: o for o in result.outcomes}

    # NVDA passed 3/3 (gemini + codex + claude in Round 2) and passed PolicyEngine
    assert by_ticker["NVDA"].consensus_approvals == 3
    assert by_ticker["NVDA"].approved_for_execution is True

    # GOOGL passed 3/3 consensus, blocked by PolicyEngine banned_ticker
    assert by_ticker["GOOGL"].consensus_approvals == 3
    assert by_ticker["GOOGL"].consensus_passed is True
    assert by_ticker["GOOGL"].approved_for_execution is False
    assert "banned_ticker" in by_ticker["GOOGL"].policy_decision.violation_rules  # type: ignore[union-attr]


def test_proposal_to_order_intent_mapping() -> None:
    prop = _make_proposal(
        "gemini",
        "SPY",
        side="buy",
        sleeve="experimental",
        instrument="long_option",
        notional_usd=45.0,
        risk_usd=45.0,
        dte=35,
        open_interest=250,
        bid_price=1.00,
        ask_price=1.05,
        is_closing=False,
        is_covered=False,
    )
    intent = proposal_to_order_intent(prop, trade_date=date(2026, 12, 30))
    assert intent.ticker == "SPY"
    assert intent.side == "buy"
    assert intent.sleeve == Sleeve.EXPERIMENTAL
    assert intent.instrument == InstrumentType.LONG_OPTION
    assert intent.notional_usd == 45.0
    assert intent.risk_usd == 45.0
    assert intent.dte == 35
    assert intent.open_interest == 250
    assert intent.bid_price == 1.00
    assert intent.ask_price == 1.05
    assert intent.trade_date == date(2026, 12, 30)


# ---------------------------------------------------------------------------
# 6. Hardening regressions (NEU-171 / NEU-170 follow-ups)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_run_date",
    [
        "not-a-date",
        "2026-13-45",
        "20261230",
        "2026-12-30T10:00:00Z",
        "",
        "   ",
        20261230,
    ],
)
def test_malformed_run_date_raises_value_error_without_creating_session(
    bad_run_date: Any,
) -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={"gemini": [_make_proposal("gemini", "AAPL")]}
    )
    engine = DeliberationEngine(providers, store)

    with pytest.raises(ValueError, match="run_date"):
        engine.run_session(
            snapshot={"equity_usd": 1000.0},
            account_state=_healthy_account(),
            run_date=bad_run_date,
        )

    assert store.list_sessions() == []


def test_non_sequence_and_str_bytes_payloads_record_single_provider_error() -> None:
    store = _new_store()

    class BadPayloadProviders:
        providers = SUPPORTED_PROVIDERS

        def run_pitch(
            self,
            agent_name: str,
            snapshot: Mapping[str, Any],
            *,
            max_proposals: int = 3,
            timeout_seconds: float | None = None,
        ) -> ProviderCallResult:
            if agent_name == "gemini":
                # str is a Sequence in Python; must NOT iterate character-by-character
                return ProviderCallResult(
                    agent_name=agent_name,
                    ok=True,
                    parsed_payload="NVDA",
                    raw_output='"NVDA"',
                    error=None,
                    duration_ms=1.0,
                )
            if agent_name == "codex":
                # dict is not a Sequence; must record a single error instead of silently []
                return ProviderCallResult(
                    agent_name=agent_name,
                    ok=True,
                    parsed_payload={"ticker": "MSFT"},
                    raw_output='{"ticker": "MSFT"}',
                    error=None,
                    duration_ms=1.0,
                )
            return ProviderCallResult(
                agent_name=agent_name,
                ok=True,
                parsed_payload=[_make_proposal("claude", "AMD")],
                raw_output="[]",
                error=None,
                duration_ms=1.0,
            )

        def run_critique(
            self,
            voter_agent: str,
            proposals: Sequence[TradeProposal | Mapping[str, Any]]
            | Mapping[str, TradeProposal | Mapping[str, Any]],
            *,
            snapshot: Mapping[str, Any] | None = None,
            timeout_seconds: float | None = None,
        ) -> ProviderCallResult:
            if voter_agent == "gemini":
                return ProviderCallResult(
                    agent_name=voter_agent,
                    ok=True,
                    parsed_payload=b"APPROVE",
                    raw_output="APPROVE",
                    error=None,
                    duration_ms=1.0,
                )
            if voter_agent == "codex":
                return ProviderCallResult(
                    agent_name=voter_agent,
                    ok=True,
                    parsed_payload=None,
                    raw_output="null",
                    error=None,
                    duration_ms=1.0,
                )
            return ProviderCallResult(
                agent_name=voter_agent,
                ok=True,
                parsed_payload=[],
                raw_output="[]",
                error=None,
                duration_ms=1.0,
            )

    engine = DeliberationEngine(BadPayloadProviders(), store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert result.status == "partial"
    # gemini: 1 Round 1 str error + 1 Round 2 bytes error (never per-character!)
    assert len(result.provider_errors["gemini"]) == 2
    assert "Invalid Round 1 payload type" in result.provider_errors["gemini"][0]
    assert "Invalid Round 2 payload type" in result.provider_errors["gemini"][1]
    # codex: 1 Round 1 dict error + 1 Round 2 None error
    assert len(result.provider_errors["codex"]) == 2
    assert "Invalid Round 1 payload type" in result.provider_errors["codex"][0]
    assert "Invalid Round 2 payload type" in result.provider_errors["codex"][1]
    assert "claude" not in result.provider_errors
    assert len(result.outcomes) == 1
    assert result.outcomes[0].proposal.ticker == "AMD"


def test_session_result_to_dict_is_strictly_json_serializable() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0)],
            "codex": [],
            "claude": [],
        }
    )
    engine = DeliberationEngine(providers, store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    payload = result.to_dict()
    encoded = json.dumps(payload)  # Must succeed without custom default= serializer
    decoded = json.loads(encoded)

    assert len(decoded["outcomes"]) == 1
    intent_dict = decoded["outcomes"][0]["order_intent"]
    assert intent_dict is not None
    assert intent_dict["ticker"] == "NVDA"
    assert intent_dict["sleeve"] == "active"
    assert intent_dict["instrument"] == "stock"
    assert intent_dict["trade_date"] == "2026-12-30"
    # Verify plain str (not Enum) in raw dict before JSON round-trip
    raw_intent = payload["outcomes"][0]["order_intent"]
    assert type(raw_intent["sleeve"]) is str
    assert type(raw_intent["instrument"]) is str
    assert type(raw_intent["trade_date"]) is str


def test_mid_session_exception_marks_session_failed_before_reraising() -> None:
    store = _new_store()
    providers = MockCouncilProviders(
        pitches={
            "gemini": [_make_proposal("gemini", "NVDA", notional_usd=150.0, risk_usd=20.0)],
            "codex": [],
            "claude": [],
        }
    )

    class FailingPolicyEngine(PolicyEngine):
        def evaluate(self, intent: Any, account: Any) -> Any:
            raise RuntimeError("boom mid-session")

    engine = DeliberationEngine(providers, store, policy_engine=FailingPolicyEngine())
    with pytest.raises(RuntimeError, match="boom mid-session"):
        engine.run_session(
            snapshot={"equity_usd": 1000.0},
            account_state=_healthy_account(),
            run_date="2026-12-30",
        )

    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["status"] == "failed"
    assert sessions[0]["completed_at"] is not None
    assert "unhandled_error: boom mid-session" in (sessions[0]["summary"] or "")


def test_dict_payloads_with_spoofed_or_invalid_agent_names_are_enforced() -> None:
    store = _new_store()

    class SpoofingDictProviders:
        providers = SUPPORTED_PROVIDERS

        def run_pitch(
            self,
            agent_name: str,
            snapshot: Mapping[str, Any],
            *,
            max_proposals: int = 3,
            timeout_seconds: float | None = None,
        ) -> ProviderCallResult:
            if agent_name == "gemini":
                prop_dict = _make_proposal("gemini", "NVDA").to_dict()
                prop_dict["agent_name"] = "claude"  # spoofed peer name
                return ProviderCallResult(
                    agent_name=agent_name,
                    ok=True,
                    parsed_payload=[prop_dict],
                    raw_output="[]",
                    error=None,
                    duration_ms=1.0,
                )
            if agent_name == "codex":
                prop_dict = _make_proposal("codex", "MSFT").to_dict()
                prop_dict["agent_name"] = 12345  # malformed non-str agent_name
                return ProviderCallResult(
                    agent_name=agent_name,
                    ok=True,
                    parsed_payload=[prop_dict],
                    raw_output="[]",
                    error=None,
                    duration_ms=1.0,
                )
            return ProviderCallResult(
                agent_name=agent_name,
                ok=True,
                parsed_payload=[],
                raw_output="[]",
                error=None,
                duration_ms=1.0,
            )

        def run_critique(
            self,
            voter_agent: str,
            proposals: Sequence[TradeProposal | Mapping[str, Any]]
            | Mapping[str, TradeProposal | Mapping[str, Any]],
            *,
            snapshot: Mapping[str, Any] | None = None,
            timeout_seconds: float | None = None,
        ) -> ProviderCallResult:
            assert isinstance(proposals, Mapping)
            votes: list[dict[str, Any]] = []
            for pid, prop in proposals.items():
                if isinstance(prop, TradeProposal) and prop.agent_name != voter_agent:
                    votes.append(
                        {
                            "proposal_id": pid,
                            # Spoofed/malformed voter_agent must be overridden to voter_agent
                            "voter_agent": "gemini" if voter_agent == "codex" else "   ",
                            "verdict": "APPROVE",
                            "confidence": 0.9,
                            "critique": f"{voter_agent} critiqued {prop.ticker}",
                            "rationale": "Solid setup",
                        }
                    )
            return ProviderCallResult(
                agent_name=voter_agent,
                ok=True,
                parsed_payload=votes,
                raw_output="[]",
                error=None,
                duration_ms=1.0,
            )

    engine = DeliberationEngine(SpoofingDictProviders(), store)
    result = engine.run_session(
        snapshot={"equity_usd": 1000.0},
        account_state=_healthy_account(),
        run_date="2026-12-30",
    )

    assert result.status == "completed"
    assert result.provider_errors == {}
    by_ticker = {o.proposal.ticker: o for o in result.outcomes}
    assert by_ticker["NVDA"].proposal.agent_name == "gemini"
    assert by_ticker["NVDA"].consensus_approvals == 3
    assert {c.voter_agent for c in by_ticker["NVDA"].critiques} == {"codex", "claude"}
    assert by_ticker["MSFT"].proposal.agent_name == "codex"
    assert by_ticker["MSFT"].consensus_approvals == 3
    assert {c.voter_agent for c in by_ticker["MSFT"].critiques} == {"gemini", "claude"}
