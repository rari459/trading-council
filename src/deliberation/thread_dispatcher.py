"""Event-driven Investment Committee (IC) thread dispatcher & market-hours guard.

Processes persisted ``thread_events`` queued in :class:`src.council_store.CouncilStore`
for Trading Council v3.1 subscribed thread deliberation:

- ``memo_posted``: runs a single peer desk red-team review via
  :meth:`InvestmentCommitteeEngine.run_single_peer_reply`. When the round
  completes, enqueues ``consensus_approved`` (on ``CONSENSUS_APPROVED``),
  enqueues ``revision_requested`` for the originating desk (on ``IN_REVISION``
  when ``round_num < max_rounds``), or ensures the thread is ``KILLED`` once
  ``max_rounds`` is exhausted without approval.
- ``revision_requested`` / ``cio_challenge``: guards against terminal threads
  (``KILLED`` / ``EXECUTED``) and the ``max_rounds`` cap, then runs
  :meth:`InvestmentCommitteeEngine.run_single_revision` (forwarding
  ``cio_challenge_body`` for ``cio_challenge`` events), persisting Memo ``v+1``
  and emitting ``memo_posted`` events for all subscribed peer desks.
- ``consensus_approved``: enforces the US regular equity market-hours guard
  (:func:`is_us_equity_market_open`). Outside regular hours, records
  ``queued_for_market_open: True`` in ``execution_audit`` while keeping the
  thread ``CONSENSUS_APPROVED``. During regular hours, delegates to the
  fail-closed :class:`src.execution.auto_executor.AutoExecutionPipeline`.

Domain isolation: zero ``neuros`` imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from src.connectors.portfolio_sync import build_account_state_from_snapshot
from src.council_store import CouncilStore
from src.deliberation.ic_engine import InvestmentCommitteeEngine
from src.deliberation.ic_models import (
    DEFAULT_MAX_ROUNDS,
    MAX_VERSION_NUM,
    resolve_max_rounds,
)
from src.execution.auto_executor import AutoExecutionOutcome, AutoExecutionPipeline
from src.policy import AccountState

US_EASTERN_TZ = ZoneInfo("America/New_York")
US_EQUITY_MARKET_OPEN = time(9, 30)
US_EQUITY_MARKET_CLOSE = time(16, 0)

_TERMINAL_THREAD_STATUSES = frozenset({"KILLED", "EXECUTED"})


def _to_eastern(now: datetime | None = None) -> datetime:
    """Convert ``now`` to ``America/New_York`` (naive datetimes treated as UTC)."""
    if now is None:
        return datetime.now(US_EASTERN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).astimezone(US_EASTERN_TZ)
    return now.astimezone(US_EASTERN_TZ)


def _to_utc_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp for ``now`` (or current UTC time)."""
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).isoformat()
    return now.astimezone(timezone.utc).isoformat()


def is_us_equity_market_open(now: datetime | None = None) -> bool:
    """Return True during US regular equity market hours (Mon-Fri, 09:30 <= t < 16:00 ET).

    Naive ``datetime`` inputs are interpreted as UTC before converting to
    ``America/New_York``.
    """
    et_now = _to_eastern(now)
    if et_now.weekday() >= 5:
        return False
    current_time = et_now.time()
    return US_EQUITY_MARKET_OPEN <= current_time < US_EQUITY_MARKET_CLOSE


@dataclass(frozen=True)
class DispatchedEventResult:
    """Outcome of dispatching a single claimed ``thread_events`` row."""

    event_id: str
    thread_id: str
    event_type: str
    target_desk_id: str | None
    round_num: int
    status: str  # "done" or "failed"
    action: str
    enqueued_event_ids: tuple[str, ...] = ()
    desk_calls: int = 0
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "thread_id": self.thread_id,
            "event_type": self.event_type,
            "target_desk_id": self.target_desk_id,
            "round_num": self.round_num,
            "status": self.status,
            "action": self.action,
            "enqueued_event_ids": list(self.enqueued_event_ids),
            "desk_calls": self.desk_calls,
            "details": dict(self.details),
            "error": self.error,
        }


@dataclass(frozen=True)
class DispatchBatchResult:
    """Aggregate result returned by :meth:`ThreadEventDispatcher.process_pending_events`."""

    claimed: int
    completed: int
    failed: int
    desk_calls: int
    events: tuple[DispatchedEventResult, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "claimed": self.claimed,
            "completed": self.completed,
            "failed": self.failed,
            "desk_calls": self.desk_calls,
            "events": [e.to_dict() for e in self.events],
        }


class ThreadEventDispatcher:
    """Event-driven dispatcher for v3.1 IC thread deliberation and guarded execution."""

    def __init__(
        self,
        store: CouncilStore,
        ic_engine: InvestmentCommitteeEngine,
        auto_executor: AutoExecutionPipeline | None = None,
        max_rounds: int | None = None,
        portfolio_snapshot_fn: Callable[[], Mapping[str, Any]] | None = None,
        account_state_fn: Callable[[], AccountState] | None = None,
    ) -> None:
        if max_rounds is not None:
            resolved_max_rounds = resolve_max_rounds(max_rounds)
        else:
            engine_max_rounds = getattr(ic_engine, "max_rounds", None)
            if isinstance(engine_max_rounds, int) and not isinstance(engine_max_rounds, bool):
                resolved_max_rounds = resolve_max_rounds(engine_max_rounds)
            else:
                resolved_max_rounds = resolve_max_rounds()
        self.store = store
        self.ic_engine = ic_engine
        self.auto_executor = auto_executor
        self.max_rounds = resolved_max_rounds
        self.portfolio_snapshot_fn = portfolio_snapshot_fn
        self.account_state_fn = account_state_fn

    def _load_portfolio_snapshot(self) -> Mapping[str, Any] | None:
        if self.portfolio_snapshot_fn is None:
            return None
        snapshot = self.portfolio_snapshot_fn()
        if snapshot is not None and not isinstance(snapshot, Mapping):
            raise TypeError(
                f"portfolio_snapshot_fn must return a Mapping or None, got {type(snapshot).__name__}"
            )
        return snapshot

    def _resolve_account_state(
        self,
        portfolio_snapshot: Mapping[str, Any] | None = None,
    ) -> AccountState:
        if self.account_state_fn is not None:
            state = self.account_state_fn()
            if not isinstance(state, AccountState):
                raise TypeError(
                    f"account_state_fn must return an AccountState, got {type(state).__name__}"
                )
            return state

        if isinstance(portfolio_snapshot, Mapping):
            raw_account = portfolio_snapshot.get("account")
            if isinstance(raw_account, Mapping):
                normalized_account = dict(raw_account)
                if normalized_account.get("equity") is None:
                    for key in ("equity_usd", "portfolio_equity", "total_equity", "total"):
                        val = normalized_account.get(key)
                        if val is not None and not isinstance(val, bool):
                            normalized_account["equity"] = val
                            break
                normalized_snapshot = dict(portfolio_snapshot)
                normalized_snapshot["account"] = normalized_account
                return build_account_state_from_snapshot(
                    normalized_snapshot,
                    connector=getattr(self.auto_executor, "connector", None),
                )

        raise ValueError(
            "account_state_fn is required when auto_executor is configured for consensus_approved events"
        )

    @staticmethod
    def _extract_payload(event: Mapping[str, Any]) -> dict[str, Any]:
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            return dict(payload)
        return {}

    @staticmethod
    def _extract_cio_challenge_body(payload: Mapping[str, Any]) -> str | None:
        for key in ("cio_challenge_body", "body", "challenge", "message", "comment"):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def _handle_memo_posted(
        self,
        event: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
        event_id = str(event["event_id"])
        thread_id = str(event["thread_id"])
        round_num = int(event.get("round_num") or 1)
        target_desk_id = event.get("target_desk_id")
        if not isinstance(target_desk_id, str) or not target_desk_id.strip():
            raise ValueError(f"memo_posted event {event_id!r} missing target_desk_id")
        target_desk_id = target_desk_id.strip()

        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        status = str(detail.get("status") or "")
        current_round = int(detail.get("current_round") or 1)
        if status in _TERMINAL_THREAD_STATUSES or status == "CONSENSUS_APPROVED":
            return (
                "peer_reply_skipped_terminal",
                (),
                0,
                {"thread_status": status, "current_round": current_round},
            )
        if current_round > round_num:
            return (
                "peer_reply_skipped_stale_round",
                (),
                0,
                {"thread_status": status, "current_round": current_round, "event_round": round_num},
            )

        raw_rev_id = payload.get("revision_id")
        revision_id = str(raw_rev_id).strip() if isinstance(raw_rev_id, str) and raw_rev_id.strip() else None

        portfolio_snapshot = self._load_portfolio_snapshot()
        reply_res = self.ic_engine.run_single_peer_reply(
            thread_id=thread_id,
            round_num=round_num,
            desk_id=target_desk_id,
            revision_id=revision_id,
            portfolio_snapshot=portfolio_snapshot,
        )

        skipped = bool(reply_res.get("skipped"))
        desk_calls = 0 if (skipped and reply_res.get("desk_run") is None) else 1
        round_complete = bool(reply_res.get("round_complete"))
        enqueued_ids: list[str] = []
        details: dict[str, Any] = {
            "reply_id": reply_res.get("reply_id"),
            "round_complete": round_complete,
        }
        if skipped:
            details["skipped"] = True
            if reply_res.get("reason") is not None:
                details["reason"] = reply_res.get("reason")
            return ("peer_reply_skipped", (), desk_calls, details)

        if not round_complete:
            return ("peer_reply_recorded", (), desk_calls, details)

        updated_detail = self.store.get_thread_detail(thread_id)
        if updated_detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        updated_status = str(updated_detail.get("status") or "")
        originating_desk = str(updated_detail.get("originating_desk") or "").strip()
        latest_revision_id = revision_id or updated_detail.get("latest_revision_id")
        details["thread_status"] = updated_status

        if updated_status == "CONSENSUS_APPROVED":
            dedup_key = f"{thread_id}:r{round_num}:system:consensus_approved"
            new_eid = self.store.enqueue_thread_event(
                thread_id=thread_id,
                event_type="consensus_approved",
                target_desk_id=None,
                round_num=round_num,
                payload={
                    "revision_id": latest_revision_id,
                    "round_num": round_num,
                },
                dedup_key=dedup_key,
            )
            if new_eid is not None:
                enqueued_ids.append(new_eid)
            details["dedup_key"] = dedup_key
            return ("round_completed_approved", tuple(enqueued_ids), desk_calls, details)

        if updated_status == "IN_REVISION" and round_num < self.max_rounds:
            dedup_key = f"{thread_id}:r{round_num}:{originating_desk}:revision_requested"
            new_eid = self.store.enqueue_thread_event(
                thread_id=thread_id,
                event_type="revision_requested",
                target_desk_id=originating_desk or None,
                round_num=round_num,
                payload={
                    "revision_id": latest_revision_id,
                    "round_num": round_num,
                },
                dedup_key=dedup_key,
            )
            if new_eid is not None:
                enqueued_ids.append(new_eid)
            details["dedup_key"] = dedup_key
            return ("round_completed_revision_enqueued", tuple(enqueued_ids), desk_calls, details)

        if round_num >= self.max_rounds and updated_status != "CONSENSUS_APPROVED":
            if updated_status != "KILLED":
                self.store.update_thread_status(
                    thread_id,
                    "KILLED",
                    current_round=round_num,
                )
                details["thread_status"] = "KILLED"
            return ("round_completed_killed_max_rounds", (), desk_calls, details)

        return ("round_completed_killed", (), desk_calls, details)

    def _handle_revision_or_challenge(
        self,
        event: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
        thread_id = str(event["thread_id"])
        event_type = str(event.get("event_type") or "").strip().lower()
        event_round = int(event.get("round_num") or 1)

        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        status = str(detail.get("status") or "")
        current_round = int(detail.get("current_round") or 1)
        if status in _TERMINAL_THREAD_STATUSES:
            return (
                "revision_skipped_terminal",
                (),
                0,
                {"thread_status": status, "current_round": current_round},
            )
        revisions = detail.get("revisions") or []
        latest_version = int(revisions[-1].get("version_num") or 0) if revisions else 0
        if current_round >= self.max_rounds or latest_version >= MAX_VERSION_NUM:
            if status == "IN_REVISION":
                self.store.update_thread_status(
                    thread_id,
                    "KILLED",
                    current_round=current_round,
                )
                status = "KILLED"
            return (
                "revision_skipped_max_rounds",
                (),
                0,
                {"thread_status": status, "current_round": current_round},
            )
        if event_type == "revision_requested" and current_round > event_round:
            return (
                "revision_skipped_stale_round",
                (),
                0,
                {"thread_status": status, "current_round": current_round, "event_round": event_round},
            )

        cio_challenge_body = (
            self._extract_cio_challenge_body(payload)
            if event_type == "cio_challenge"
            else None
        )
        portfolio_snapshot = self._load_portfolio_snapshot()
        rev_res = self.ic_engine.run_single_revision(
            thread_id=thread_id,
            portfolio_snapshot=portfolio_snapshot,
            trigger_reason=event_type,
            cio_challenge_body=cio_challenge_body,
            emit_events=True,
        )

        desk_calls = 1 if (rev_res.get("desk_run") is not None or rev_res.get("revised")) else 0
        emitted = tuple(str(eid) for eid in (rev_res.get("emitted_event_ids") or ()))
        details = {
            "revised": bool(rev_res.get("revised")),
            "round_num": rev_res.get("round_num"),
            "revision_id": rev_res.get("revision_id"),
            "reason": rev_res.get("reason"),
        }
        action = "revision_published" if rev_res.get("revised") else "revision_not_published"
        return (action, emitted, desk_calls, details)

    def _handle_consensus_approved(
        self,
        event: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
        thread_id = str(event["thread_id"])
        event_round = int(event.get("round_num") or 1)
        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        status = str(detail.get("status") or "")
        current_round = int(detail.get("current_round") or 1)
        if status != "CONSENSUS_APPROVED":
            return (
                "execution_skipped_ineligible_status",
                (),
                0,
                {"thread_status": status},
            )
        if current_round > event_round:
            return (
                "execution_skipped_stale_round",
                (),
                0,
                {
                    "thread_status": status,
                    "current_round": current_round,
                    "event_round": event_round,
                },
            )

        if not is_us_equity_market_open(now=now):
            checked_at = _to_utc_iso(now)
            exec_audit = {
                "status": "queued_for_market_open",
                "queued_for_market_open": True,
                "checked_at": checked_at,
            }
            self.store.update_thread_status(
                thread_id,
                "CONSENSUS_APPROVED",
                execution_audit=exec_audit,
            )
            return (
                "execution_queued_for_market_open",
                (),
                0,
                {"execution_audit": exec_audit},
            )

        if self.auto_executor is None:
            return (
                "execution_skipped_no_executor",
                (),
                0,
                {"thread_status": status},
            )

        portfolio_snapshot = self._load_portfolio_snapshot()
        account_state = self._resolve_account_state(portfolio_snapshot)
        account_snapshot: Mapping[str, Any] | None = None
        if getattr(self.auto_executor, "connector", None) is None and isinstance(portfolio_snapshot, Mapping):
            raw_account = portfolio_snapshot.get("account")
            if isinstance(raw_account, Mapping):
                account_snapshot = dict(raw_account)

        trade_date = _to_eastern(now).date()
        execute_fn = getattr(self.auto_executor, "execute_thread", None)
        if callable(execute_fn):
            outcome = execute_fn(
                thread_id,
                account_state,
                account_snapshot=account_snapshot,
                trade_date=trade_date,
            )
        else:
            fallback_fn = getattr(self.auto_executor, "execute_approved_thread", None)
            if not callable(fallback_fn):
                raise AttributeError(
                    "auto_executor must implement execute_thread(...) or execute_approved_thread(...)"
                )
            outcome = fallback_fn(
                thread_id=thread_id,
                account_state=account_state,
                account_snapshot=account_snapshot,
                trade_date=trade_date,
            )

        outcome_dict = (
            outcome.to_dict()
            if isinstance(outcome, AutoExecutionOutcome) or hasattr(outcome, "to_dict")
            else {"outcome": outcome}
        )
        return ("execution_completed", (), 0, {"execution_outcome": outcome_dict})

    def _dispatch_single_event(
        self,
        event: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
        event_type = str(event.get("event_type") or "").strip().lower()
        payload = self._extract_payload(event)

        if event_type == "memo_posted":
            return self._handle_memo_posted(event, payload)
        if event_type in ("revision_requested", "cio_challenge"):
            return self._handle_revision_or_challenge(event, payload)
        if event_type == "consensus_approved":
            return self._handle_consensus_approved(event, now=now)
        if event_type == "peer_replied":
            return ("peer_replied_acknowledged", (), 0, {})
        raise ValueError(f"Unsupported thread event_type: {event_type!r}")

    def process_pending_events(
        self,
        max_events: int = 10,
        *,
        now: datetime | None = None,
    ) -> DispatchBatchResult:
        """Claim and dispatch up to ``max_events`` pending ``thread_events`` rows."""
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 0:
            raise ValueError(f"max_events must be an integer >= 0, got {max_events!r}")
        if max_events == 0:
            return DispatchBatchResult(claimed=0, completed=0, failed=0, desk_calls=0, events=())

        claimed_events = self.store.claim_next_thread_events(limit=max_events)
        if not claimed_events:
            return DispatchBatchResult(claimed=0, completed=0, failed=0, desk_calls=0, events=())

        results: list[DispatchedEventResult] = []
        completed = 0
        failed = 0
        total_desk_calls = 0

        for event in claimed_events:
            event_id = str(event["event_id"])
            thread_id = str(event["thread_id"])
            event_type = str(event.get("event_type") or "")
            target_desk_id = event.get("target_desk_id")
            round_num = int(event.get("round_num") or 1)

            try:
                action, enqueued_ids, desk_calls, details = self._dispatch_single_event(
                    event,
                    now=now,
                )
            except Exception as exc:
                self.store.fail_thread_event(event_id, str(exc))
                failed += 1
                results.append(
                    DispatchedEventResult(
                        event_id=event_id,
                        thread_id=thread_id,
                        event_type=event_type,
                        target_desk_id=target_desk_id,
                        round_num=round_num,
                        status="failed",
                        action="error",
                        enqueued_event_ids=(),
                        desk_calls=0,
                        details={},
                        error=str(exc),
                    )
                )
                continue

            self.store.complete_thread_event(event_id)
            completed += 1
            total_desk_calls += desk_calls
            results.append(
                DispatchedEventResult(
                    event_id=event_id,
                    thread_id=thread_id,
                    event_type=event_type,
                    target_desk_id=target_desk_id,
                    round_num=round_num,
                    status="done",
                    action=action,
                    enqueued_event_ids=enqueued_ids,
                    desk_calls=desk_calls,
                    details=details,
                    error=None,
                )
            )

        return DispatchBatchResult(
            claimed=len(claimed_events),
            completed=completed,
            failed=failed,
            desk_calls=total_desk_calls,
            events=tuple(results),
        )


__all__ = [
    "DispatchBatchResult",
    "DispatchedEventResult",
    "ThreadEventDispatcher",
    "US_EASTERN_TZ",
    "US_EQUITY_MARKET_CLOSE",
    "US_EQUITY_MARKET_OPEN",
    "is_us_equity_market_open",
]
