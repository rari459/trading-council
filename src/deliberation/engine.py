"""3-round Trading Council deliberation engine and deterministic PolicyEngine gate.

Pure-Python domain module (zero ``neuros`` imports) orchestrating:
- Round 1 (Pitch): Parallel trade proposals from the 3-agent council
  (``gemini``, ``codex``, ``claude``) via ``ThreadPoolExecutor(max_workers=3)``.
- Round 2 (Cross-Critique & Vote): Parallel peer red-teaming and voting
  (``APPROVE`` / ``REVISE`` / ``REJECT`` + confidence + rationale).
- Round 3 (Consensus & PolicyEngine Gate):
  - Deterministic ``>= 2/3`` consensus rule: each proposal's author counts as
    1 implicit ``APPROVE`` vote, plus at most 1 authenticated vote from each
    peer council member (self-votes and unknown proposal IDs are ignored).
    For a 3-agent council, ``required_approvals = ceil(3 * 2 / 3) = 2``, so at
    least 1 peer must vote ``APPROVE`` (2/3 total) to advance; 1/3 approval is
    rejected before execution.
  - Every consensus-passing proposal is mapped to ``src.policy.OrderIntent``
    and evaluated through ``PolicyEngine.evaluate(intent, account_state)``
    across all protected-core hard limits before any execution is permitted.
  - Every proposal verdict and session summary is persisted to ``CouncilStore``.
"""

from __future__ import annotations

import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from src.council_store import CouncilStore
from src.deliberation.providers import (
    CritiqueVote,
    ProviderCallResult,
    SUPPORTED_PROVIDERS,
    TradeProposal,
)
from src.policy import (
    AccountState,
    InstrumentType,
    KillSwitchLevel,
    OrderIntent,
    PolicyDecision,
    PolicyEngine,
    Sleeve,
)


class DeliberationProvider(Protocol):
    """Protocol satisfied by ``CLIProviderRunner`` and test doubles."""

    def run_pitch(
        self,
        agent_name: str,
        snapshot: Mapping[str, Any],
        *,
        max_proposals: int = 3,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult: ...

    def run_critique(
        self,
        voter_agent: str,
        proposals: Sequence[TradeProposal | Mapping[str, Any]]
        | Mapping[str, TradeProposal | Mapping[str, Any]],
        *,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult: ...


def proposal_to_order_intent(
    proposal: TradeProposal,
    *,
    trade_date: date | None = None,
    is_day_trade: bool = False,
) -> OrderIntent:
    """Map a validated Round 1 ``TradeProposal`` into a ``PolicyEngine`` ``OrderIntent``."""
    return OrderIntent(
        ticker=proposal.ticker,
        side=proposal.side,
        sleeve=Sleeve(proposal.sleeve),
        instrument=InstrumentType(proposal.instrument),
        notional_usd=proposal.notional_usd,
        risk_usd=proposal.risk_usd,
        is_closing=proposal.is_closing,
        is_day_trade=is_day_trade,
        trade_date=trade_date,
        is_covered=proposal.is_covered,
        open_interest=proposal.open_interest,
        bid_price=proposal.bid_price,
        ask_price=proposal.ask_price,
        dte=proposal.dte,
    )


def required_consensus_approvals(council_size: int) -> int:
    """Return the minimum approvals required for ``>= 2/3`` council consensus."""
    if isinstance(council_size, bool) or council_size < 1:
        raise ValueError(f"council_size must be >= 1, got {council_size!r}")
    return math.ceil(council_size * 2 / 3)


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_iso_date(run_date: str) -> date:
    """Strictly validate an ISO-8601 ``YYYY-MM-DD`` date string (fail-closed)."""
    if not isinstance(run_date, str):
        raise ValueError(
            f"run_date must be an ISO-8601 YYYY-MM-DD string, got {type(run_date).__name__}"
        )
    cleaned = run_date.strip()
    if not _ISO_DATE_RE.fullmatch(cleaned):
        raise ValueError(
            f"run_date must be an ISO-8601 YYYY-MM-DD string, got {run_date!r}"
        )
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"run_date must be a valid ISO-8601 YYYY-MM-DD date, got {run_date!r}"
        ) from exc


def _is_valid_payload_sequence(payload: Any) -> bool:
    """Return True iff *payload* is a non-string/bytes Sequence."""
    return isinstance(payload, Sequence) and not isinstance(
        payload, (str, bytes, bytearray)
    )


def _advance_account_state(account: AccountState, intent: OrderIntent) -> AccountState:
    """Project an allowed non-closing order onto a working ``AccountState`` copy.

    Ensures multiple consensus-passing proposals within the same session cannot
    collectively breach account-wide active risk ($400), active position count,
    experimental sleeve cap, or weekly trade limits.
    """
    if intent.is_closing:
        return account

    open_active_risk = account.open_active_risk_usd
    open_active_positions = account.open_active_positions
    open_experimental_value = account.open_experimental_value_usd

    if intent.sleeve in (Sleeve.ACTIVE, Sleeve.EXPERIMENTAL):
        open_active_risk += intent.risk_usd
    if intent.sleeve == Sleeve.ACTIVE:
        open_active_positions += 1
    elif intent.sleeve == Sleeve.EXPERIMENTAL:
        open_experimental_value += intent.notional_usd

    return replace(
        account,
        open_active_risk_usd=open_active_risk,
        open_active_positions=open_active_positions,
        open_experimental_value_usd=open_experimental_value,
        new_trades_this_week=account.new_trades_this_week + 1,
        day_trades_last_5_trading_days=(
            account.day_trades_last_5_trading_days + (1 if intent.is_day_trade else 0)
        ),
    )


@dataclass(frozen=True)
class ProposalOutcome:
    """Structured outcome for a single persisted proposal after all 3 rounds."""

    proposal_id: str
    proposal: TradeProposal
    critiques: tuple[CritiqueVote, ...]
    consensus_approvals: int
    consensus_total: int
    required_approvals: int
    consensus_passed: bool
    order_intent: OrderIntent | None
    policy_decision: PolicyDecision | None
    policy_verdict_id: str | None
    approved_for_execution: bool

    def to_dict(self) -> dict[str, Any]:
        decision_dict: dict[str, Any] | None = None
        if self.policy_decision is not None:
            decision_dict = {
                "allowed": self.policy_decision.allowed,
                "kill_switch_level": self.policy_decision.kill_switch_level.value,
                "size_multiplier": self.policy_decision.size_multiplier,
                "violations": [
                    {"rule": v.rule, "message": v.message}
                    for v in self.policy_decision.violations
                ],
            }
        order_intent_dict: dict[str, Any] | None = None
        if self.order_intent is not None:
            order_intent_dict = {
                **asdict(self.order_intent),
                "sleeve": self.order_intent.sleeve.value,
                "instrument": self.order_intent.instrument.value,
                "trade_date": (
                    self.order_intent.trade_date.isoformat()
                    if self.order_intent.trade_date is not None
                    else None
                ),
            }
        return {
            "proposal_id": self.proposal_id,
            "proposal": self.proposal.to_dict(),
            "critiques": [c.to_dict() for c in self.critiques],
            "consensus_approvals": self.consensus_approvals,
            "consensus_total": self.consensus_total,
            "required_approvals": self.required_approvals,
            "consensus_passed": self.consensus_passed,
            "order_intent": order_intent_dict,
            "policy_decision": decision_dict,
            "policy_verdict_id": self.policy_verdict_id,
            "approved_for_execution": self.approved_for_execution,
        }


@dataclass(frozen=True)
class SessionResult:
    """Structured result returned by ``DeliberationEngine.run_session``."""

    session_id: str
    run_date: str
    status: str
    trigger_source: str
    summary: str
    outcomes: tuple[ProposalOutcome, ...]
    pitch_results: Mapping[str, ProviderCallResult]
    critique_results: Mapping[str, ProviderCallResult]
    provider_errors: Mapping[str, tuple[str, ...]]

    @property
    def approved_outcomes(self) -> tuple[ProposalOutcome, ...]:
        """Proposals that passed both >=2/3 council consensus and PolicyEngine."""
        return tuple(o for o in self.outcomes if o.approved_for_execution)

    @property
    def consensus_rejected_outcomes(self) -> tuple[ProposalOutcome, ...]:
        """Proposals rejected before execution for failing >=2/3 consensus."""
        return tuple(o for o in self.outcomes if not o.consensus_passed)

    @property
    def policy_blocked_outcomes(self) -> tuple[ProposalOutcome, ...]:
        """Proposals that passed consensus but were blocked by PolicyEngine."""
        return tuple(
            o
            for o in self.outcomes
            if o.consensus_passed and not o.approved_for_execution
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "run_date": self.run_date,
            "status": self.status,
            "trigger_source": self.trigger_source,
            "summary": self.summary,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "approved_proposal_ids": [o.proposal_id for o in self.approved_outcomes],
            "provider_errors": {k: list(v) for k, v in self.provider_errors.items()},
        }


class DeliberationEngine:
    """Orchestrates a 3-round council deliberation session and PolicyEngine gate.

    Consensus Rule (Explicit & Deterministic)
    -----------------------------------------
    - The council consists of ``N`` distinct agents (default 3: ``gemini``,
      ``codex``, ``claude``).
    - Each proposal's authoring agent counts as **1 implicit ``APPROVE``** vote
      for their own pitch.
    - Each peer agent (``voter != proposer``) casts at most 1 authenticated
      vote in Round 2 (``APPROVE``, ``REVISE``, or ``REJECT``). Self-votes,
      duplicate votes from the same peer, and votes for unknown proposals are
      ignored.
    - A proposal passes consensus iff
      ``(1 + peer_approvals) >= ceil(N * 2 / 3)``.
      For the 3-agent council this requires ``>= 2/3`` approvals (author + at
      least 1 peer ``APPROVE``). Proposals with ``1/3`` approval are rejected
      before execution.
    """

    def __init__(
        self,
        providers: DeliberationProvider,
        store: CouncilStore,
        policy_engine: PolicyEngine | None = None,
        *,
        max_workers: int = 3,
        max_proposals_per_agent: int = 3,
    ) -> None:
        if isinstance(max_workers, bool) or max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers!r}")
        if isinstance(max_proposals_per_agent, bool) or max_proposals_per_agent < 1:
            raise ValueError(
                f"max_proposals_per_agent must be >= 1, got {max_proposals_per_agent!r}"
            )
        self.providers = providers
        self.store = store
        self.policy_engine = policy_engine or PolicyEngine()
        self.max_workers = max_workers
        self.max_proposals_per_agent = max_proposals_per_agent

    def _resolve_agents(self) -> tuple[str, ...]:
        raw_agents = getattr(self.providers, "providers", SUPPORTED_PROVIDERS)
        seen: list[str] = []
        for agent in raw_agents:
            name = str(agent).strip().lower()
            if name and name not in seen:
                seen.append(name)
        if not seen:
            return SUPPORTED_PROVIDERS
        return tuple(seen)

    def _safe_run_pitch(
        self,
        agent: str,
        snapshot: Mapping[str, Any],
        timeout_seconds: float | None,
    ) -> ProviderCallResult:
        start = time.monotonic()
        try:
            result = self.providers.run_pitch(
                agent,
                snapshot,
                max_proposals=self.max_proposals_per_agent,
                timeout_seconds=timeout_seconds,
            )
            if not isinstance(result, ProviderCallResult):
                raise TypeError(
                    f"run_pitch({agent!r}) returned {type(result).__name__}, expected ProviderCallResult"
                )
            return result
        except Exception as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            return ProviderCallResult(
                agent_name=agent,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=f"{agent} pitch failed: {exc}",
                duration_ms=duration_ms,
            )

    def _safe_run_critique(
        self,
        voter: str,
        proposals_by_id: Mapping[str, TradeProposal],
        snapshot: Mapping[str, Any],
        timeout_seconds: float | None,
    ) -> ProviderCallResult:
        has_peer_proposals = any(
            prop.agent_name != voter for prop in proposals_by_id.values()
        )
        if not has_peer_proposals:
            return ProviderCallResult(
                agent_name=voter,
                ok=True,
                parsed_payload=[],
                raw_output="",
                error=None,
                duration_ms=0.0,
            )

        start = time.monotonic()
        try:
            result = self.providers.run_critique(
                voter,
                proposals_by_id,
                snapshot=snapshot,
                timeout_seconds=timeout_seconds,
            )
            if not isinstance(result, ProviderCallResult):
                raise TypeError(
                    f"run_critique({voter!r}) returned {type(result).__name__}, expected ProviderCallResult"
                )
            return result
        except Exception as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            return ProviderCallResult(
                agent_name=voter,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=f"{voter} critique failed: {exc}",
                duration_ms=duration_ms,
            )

    def _run_round_1_pitches(
        self,
        agents: tuple[str, ...],
        snapshot: Mapping[str, Any],
        timeout_seconds: float | None,
    ) -> dict[str, ProviderCallResult]:
        worker_count = min(self.max_workers, max(1, len(agents)))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                agent: pool.submit(self._safe_run_pitch, agent, snapshot, timeout_seconds)
                for agent in agents
            }
            return {agent: futures[agent].result() for agent in agents}

    def _run_round_2_critiques(
        self,
        agents: tuple[str, ...],
        proposals_by_id: Mapping[str, TradeProposal],
        snapshot: Mapping[str, Any],
        timeout_seconds: float | None,
    ) -> dict[str, ProviderCallResult]:
        if not proposals_by_id:
            return {
                agent: ProviderCallResult(
                    agent_name=agent,
                    ok=True,
                    parsed_payload=[],
                    raw_output="",
                    error=None,
                    duration_ms=0.0,
                )
                for agent in agents
            }

        worker_count = min(self.max_workers, max(1, len(agents)))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                agent: pool.submit(
                    self._safe_run_critique,
                    agent,
                    proposals_by_id,
                    snapshot,
                    timeout_seconds,
                )
                for agent in agents
            }
            return {agent: futures[agent].result() for agent in agents}

    def run_session(
        self,
        snapshot: Mapping[str, Any],
        account_state: AccountState,
        *,
        run_date: str | None = None,
        trigger_source: str = "manual",
        timeout_seconds: float | None = None,
    ) -> SessionResult:
        """Execute a full 3-round deliberation session and persist all artifacts."""
        if run_date is None:
            trade_date = datetime.now(timezone.utc).date()
        else:
            trade_date = _parse_iso_date(run_date)
        effective_run_date = trade_date.isoformat()

        agents = self._resolve_agents()
        council_size = len(agents)
        required_approvals = required_consensus_approvals(council_size)

        session_id = self.store.create_session(
            run_date=effective_run_date,
            trigger_source=trigger_source,
            status="running",
            snapshot=dict(snapshot),
        )

        try:
            provider_errors: dict[str, list[str]] = {}

            def _record_error(agent: str, msg: str) -> None:
                provider_errors.setdefault(agent, []).append(msg)

            # ------------------------------------------------------------------
            # Round 1: Parallel Pitch
            # ------------------------------------------------------------------
            pitch_results = self._run_round_1_pitches(agents, snapshot, timeout_seconds)

            persisted_proposals: list[tuple[str, TradeProposal]] = []
            healthy_pitch_agents = 0

            for agent in agents:
                res = pitch_results[agent]
                if not res.ok:
                    _record_error(agent, res.error or f"{agent} failed during Round 1 pitch")
                    continue

                if not _is_valid_payload_sequence(res.parsed_payload):
                    _record_error(
                        agent,
                        f"Invalid Round 1 payload type for {agent}: expected sequence, got {type(res.parsed_payload).__name__}",
                    )
                    continue

                healthy_pitch_agents += 1
                raw_items = res.parsed_payload
                for item in list(raw_items)[: self.max_proposals_per_agent]:
                    try:
                        if isinstance(item, TradeProposal):
                            proposal = (
                                replace(item, agent_name=agent)
                                if item.agent_name != agent
                                else item
                            )
                        elif isinstance(item, Mapping):
                            proposal = TradeProposal.from_dict(
                                item,
                                default_agent_name=agent,
                                enforce_agent_name=True,
                            )
                        else:
                            raise ValueError(
                                f"Unsupported proposal payload element: {type(item).__name__}"
                            )
                    except Exception as exc:
                        _record_error(agent, f"Invalid Round 1 proposal skipped: {exc}")
                        continue

                    pid = self.store.save_proposal(
                        session_id=session_id,
                        agent_name=proposal.agent_name,
                        ticker=proposal.ticker,
                        side=proposal.side,
                        sleeve=proposal.sleeve,
                        instrument=proposal.instrument,
                        thesis=proposal.thesis,
                        entry_price=proposal.entry_price,
                        stop_price=proposal.stop_price,
                        target_price=proposal.target_price,
                        notional_usd=proposal.notional_usd,
                        risk_usd=proposal.risk_usd,
                        horizon=proposal.horizon,
                        raw=proposal.to_dict(),
                    )
                    persisted_proposals.append((pid, proposal))

            proposals_by_id: dict[str, TradeProposal] = dict(persisted_proposals)

            # ------------------------------------------------------------------
            # Round 2: Parallel Cross-Critique & Vote
            # ------------------------------------------------------------------
            critique_results = self._run_round_2_critiques(
                agents, proposals_by_id, snapshot, timeout_seconds
            )

            votes_by_proposal: dict[str, list[CritiqueVote]] = {
                pid: [] for pid, _ in persisted_proposals
            }
            seen_votes: set[tuple[str, str]] = set()

            for voter in agents:
                res = critique_results[voter]
                if not res.ok:
                    _record_error(voter, res.error or f"{voter} failed during Round 2 critique")
                    continue

                if not _is_valid_payload_sequence(res.parsed_payload):
                    _record_error(
                        voter,
                        f"Invalid Round 2 payload type for {voter}: expected sequence, got {type(res.parsed_payload).__name__}",
                    )
                    continue

                raw_votes = res.parsed_payload
                for item in raw_votes:
                    try:
                        if isinstance(item, CritiqueVote):
                            vote = (
                                replace(item, voter_agent=voter)
                                if item.voter_agent != voter
                                else item
                            )
                        elif isinstance(item, Mapping):
                            vote = CritiqueVote.from_dict(
                                item,
                                default_voter_agent=voter,
                                enforce_voter_agent=True,
                            )
                        else:
                            raise ValueError(
                                f"Unsupported critique payload element: {type(item).__name__}"
                            )
                    except Exception as exc:
                        _record_error(voter, f"Invalid Round 2 critique skipped: {exc}")
                        continue

                    target_prop = proposals_by_id.get(vote.proposal_id)
                    if target_prop is None:
                        continue
                    if target_prop.agent_name == voter:
                        # Proposer cannot cast an explicit peer vote on their own pitch.
                        continue
                    vote_key = (vote.proposal_id, voter)
                    if vote_key in seen_votes:
                        continue
                    seen_votes.add(vote_key)

                    self.store.save_critique(
                        session_id=session_id,
                        proposal_id=vote.proposal_id,
                        reviewer_agent=voter,
                        critique_text=vote.critique,
                    )
                    self.store.save_vote(
                        session_id=session_id,
                        proposal_id=vote.proposal_id,
                        voter_agent=voter,
                        verdict=vote.verdict,
                        confidence=vote.confidence,
                        rationale=vote.rationale,
                    )
                    votes_by_proposal[vote.proposal_id].append(vote)

            # ------------------------------------------------------------------
            # Round 3: Consensus Tally & PolicyEngine Gate
            # ------------------------------------------------------------------
            working_account = account_state
            kill_level = self.policy_engine.get_kill_switch_level(working_account.equity_usd)
            base_size_mult = (
                0.5
                if kill_level == KillSwitchLevel.HALF_SIZE
                else (0.0 if kill_level == KillSwitchLevel.STOP_NEW_TRADES else 1.0)
            )

            outcomes: list[ProposalOutcome] = []

            for pid, proposal in persisted_proposals:
                peer_votes = tuple(votes_by_proposal.get(pid, ()))
                peer_approvals = sum(1 for v in peer_votes if v.verdict == "APPROVE")
                # Proposer counts as 1 implicit APPROVE; >= 2/3 of council must approve.
                consensus_approvals = 1 + peer_approvals
                consensus_passed = consensus_approvals >= required_approvals

                if consensus_passed:
                    intent = proposal_to_order_intent(proposal, trade_date=trade_date)
                    decision = self.policy_engine.evaluate(intent, working_account)
                    violations_payload = [
                        {"rule": v.rule, "message": v.message} for v in decision.violations
                    ]
                    verdict_id = self.store.save_policy_verdict(
                        session_id=session_id,
                        proposal_id=pid,
                        allowed=decision.allowed,
                        kill_switch_level=decision.kill_switch_level.value,
                        size_multiplier=decision.size_multiplier,
                        violations=violations_payload,
                        consensus_approvals=consensus_approvals,
                        consensus_total=council_size,
                    )
                    approved_for_execution = decision.allowed
                    if approved_for_execution:
                        working_account = _advance_account_state(working_account, intent)
                    outcomes.append(
                        ProposalOutcome(
                            proposal_id=pid,
                            proposal=proposal,
                            critiques=peer_votes,
                            consensus_approvals=consensus_approvals,
                            consensus_total=council_size,
                            required_approvals=required_approvals,
                            consensus_passed=True,
                            order_intent=intent,
                            policy_decision=decision,
                            policy_verdict_id=verdict_id,
                            approved_for_execution=approved_for_execution,
                        )
                    )
                else:
                    violations_payload = [
                        {
                            "rule": "consensus_not_reached",
                            "message": (
                                f"Consensus not reached ({consensus_approvals}/{council_size} "
                                f"approvals; requires >= {required_approvals}/{council_size})."
                            ),
                        }
                    ]
                    verdict_id = self.store.save_policy_verdict(
                        session_id=session_id,
                        proposal_id=pid,
                        allowed=False,
                        kill_switch_level=kill_level.value,
                        size_multiplier=base_size_mult,
                        violations=violations_payload,
                        consensus_approvals=consensus_approvals,
                        consensus_total=council_size,
                    )
                    outcomes.append(
                        ProposalOutcome(
                            proposal_id=pid,
                            proposal=proposal,
                            critiques=peer_votes,
                            consensus_approvals=consensus_approvals,
                            consensus_total=council_size,
                            required_approvals=required_approvals,
                            consensus_passed=False,
                            order_intent=None,
                            policy_decision=None,
                            policy_verdict_id=verdict_id,
                            approved_for_execution=False,
                        )
                    )

            # ------------------------------------------------------------------
            # Finalize session status & summary
            # ------------------------------------------------------------------
            if healthy_pitch_agents == 0:
                status = "failed"
            elif provider_errors:
                status = "partial"
            else:
                status = "completed"

            approved_count = sum(1 for o in outcomes if o.approved_for_execution)
            consensus_passed_count = sum(1 for o in outcomes if o.consensus_passed)
            policy_blocked_count = consensus_passed_count - approved_count
            consensus_rejected_count = len(outcomes) - consensus_passed_count

            summary_parts = [
                f"proposals={len(outcomes)}",
                f"consensus_passed={consensus_passed_count}",
                f"policy_allowed={approved_count}",
                f"policy_blocked={policy_blocked_count}",
                f"consensus_rejected={consensus_rejected_count}",
            ]
            if provider_errors:
                failed_agents = ",".join(sorted(provider_errors.keys()))
                summary_parts.append(f"provider_errors=[{failed_agents}]")
            summary = "; ".join(summary_parts)

            self.store.complete_session(session_id=session_id, status=status, summary=summary)

            frozen_errors = {k: tuple(v) for k, v in provider_errors.items()}
            return SessionResult(
                session_id=session_id,
                run_date=effective_run_date,
                status=status,
                trigger_source=trigger_source,
                summary=summary,
                outcomes=tuple(outcomes),
                pitch_results=pitch_results,
                critique_results=critique_results,
                provider_errors=frozen_errors,
            )
        except Exception as exc:
            try:
                self.store.complete_session(
                    session_id=session_id,
                    status="failed",
                    summary=f"unhandled_error: {exc}",
                )
            except Exception:
                pass
            raise


__all__ = [
    "DeliberationEngine",
    "DeliberationProvider",
    "ProposalOutcome",
    "SessionResult",
    "proposal_to_order_intent",
    "required_consensus_approvals",
]
