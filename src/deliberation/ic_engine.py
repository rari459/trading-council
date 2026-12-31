"""Multi-Round Investment Committee (IC) Engine for Trading Council v3.

Orchestrates the full three-stage Investment Committee deliberation lifecycle:
1. Origination (`run_origination`): queries institutional IC memory, portfolio
   snapshot, and desk-specific research packets; routes core desks through
   `ProviderPoolRouter` (diversity-first + same-provider subagent failover);
   persists `research_threads` (OPEN), `memo_revisions` (v1),
   `research_citations`, and `desk_runs`; dynamically spawns specialist desks
   via `DeskRegistry.select_specialists(...)`.
2. Peer Red-Team Review (`run_red_team_round`): for every peer desk (excluding
   the originating desk), independently pulls counter-evidence via
   `ResearchToolkit.gather_red_team_packet(...)`, invokes the peer desk via
   `ProviderPoolRouter`, persists cited `RedTeamReply` records, citations, and
   `desk_runs`, evaluates round consensus via `evaluate_round_consensus(...)`,
   and updates thread status (`CONSENSUS_APPROVED`, `IN_REVISION`, or `KILLED`).
3. Revision Loop (`run_revision_loop` / `run_full_ic_cycle`): iterates up to
   `max_rounds` (default 3) for `IN_REVISION` threads — gathering targeted
   follow-up research for open `REVISE` gaps, publishing Memo v2/v3, and
   re-running peer verification until `CONSENSUS_APPROVED` or `KILLED`. When a
   thread is `KILLED`, records a concise institutional lesson in `ic_memory`.

Domain isolation: zero ``neuros`` imports.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from src.council_store import CouncilStore
from src.deliberation.ic_models import (
    DEFAULT_MAX_ROUNDS,
    MAX_VERSION_NUM,
    InvestmentMemo,
    RedTeamReply,
    RoundEvaluation,
    build_origination_prompt,
    build_red_team_prompt,
    build_revision_prompt,
    evaluate_round_consensus,
    parse_investment_memo,
    parse_red_team_reply,
)
from src.desks.registry import DeskRegistry, DeskSpec
from src.desks.router import DeskRunRecord, ProviderPoolRouter
from src.research.toolkit import ResearchCitation, ResearchPacket, ResearchToolkit

_TICKER_RE = re.compile(r"^[A-Z]{1,6}(?:\.[A-Z])?$")
_DEFAULT_FALLBACK_SYMBOL = "SPY"

_DESK_RED_TEAM_FOCUS: Mapping[str, str] = {
    "fundamental_balance_sheet": "fundamentals",
    "quant_technicals": "technicals",
    "macro_catalyst": "catalysts",
    "risk_red_team": "all",
    "options_structure": "technicals",
    "strategy_designer": "all",
    "sector_specialist": "fundamentals",
}

_GAP_OPTIONS_KEYWORDS = (
    "option",
    "spread",
    "dte",
    "implied volatility",
    "iv ",
    "iv rank",
    "skew",
    "delta",
    "gamma",
    "theta",
    "vega",
    "open interest",
    "strike",
    "chain",
)
_GAP_FUNDAMENTAL_KEYWORDS = (
    "balance sheet",
    "debt",
    "cash flow",
    "fcf",
    "margin",
    "revenue",
    "valuation",
    "p/e",
    "pe ratio",
    "sec",
    "10-k",
    "10-q",
    "filing",
    "earnings",
    "fundamental",
)
_GAP_TECHNICAL_KEYWORDS = (
    "stop",
    "entry",
    "target",
    "support",
    "resistance",
    "trend",
    "momentum",
    "volume",
    "rsi",
    "moving average",
    "volatility",
    "drawdown",
    "technical",
    "liquidity",
)
_GAP_MACRO_KEYWORDS = (
    "macro",
    "fomc",
    "cpi",
    "pce",
    "fed",
    "rates",
    "catalyst",
    "calendar",
    "politician",
    "election",
    "tariff",
    "sector",
)


@dataclass(frozen=True)
class OriginatedThreadResult:
    """Result of originating a single IC Memo v1 thread."""

    thread_id: str
    revision_id: str
    memo: InvestmentMemo
    desk_run: DeskRunRecord
    specialist_desks: tuple[str, ...]
    citations_saved: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "revision_id": self.revision_id,
            "memo": self.memo.to_dict(),
            "desk_run": self.desk_run.to_dict(),
            "specialist_desks": list(self.specialist_desks),
            "citations_saved": self.citations_saved,
        }


@dataclass(frozen=True)
class OriginationResult:
    """Aggregate result of Stage 1 IC origination across core desks."""

    threads: tuple[OriginatedThreadResult, ...]
    failed_desks: tuple[DeskRunRecord, ...]
    ic_memory_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "threads": [t.to_dict() for t in self.threads],
            "failed_desks": [r.to_dict() for r in self.failed_desks],
            "ic_memory_count": self.ic_memory_count,
        }


@dataclass(frozen=True)
class RedTeamRoundResult:
    """Result of a single Stage 2 peer red-team verification round."""

    thread_id: str
    round_num: int
    revision_id: str
    peer_desks: tuple[str, ...]
    replies: tuple[RedTeamReply, ...]
    desk_runs: tuple[DeskRunRecord, ...]
    evaluation: RoundEvaluation
    citations_saved: int
    memory_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "round_num": self.round_num,
            "revision_id": self.revision_id,
            "peer_desks": list(self.peer_desks),
            "replies": [r.to_dict() for r in self.replies],
            "desk_runs": [d.to_dict() for d in self.desk_runs],
            "evaluation": self.evaluation.to_dict(),
            "citations_saved": self.citations_saved,
            "memory_id": self.memory_id,
        }


@dataclass(frozen=True)
class ICCycleResult:
    """End-to-end result of running a full multi-round IC cycle."""

    session_id: str | None
    origination: OriginationResult
    rounds_by_thread: dict[str, list[RedTeamRoundResult]]
    approved_thread_ids: tuple[str, ...]
    killed_thread_ids: tuple[str, ...]
    in_revision_thread_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "origination": self.origination.to_dict(),
            "rounds_by_thread": {
                tid: [r.to_dict() for r in rounds]
                for tid, rounds in self.rounds_by_thread.items()
            },
            "approved_thread_ids": list(self.approved_thread_ids),
            "killed_thread_ids": list(self.killed_thread_ids),
            "in_revision_thread_ids": list(self.in_revision_thread_ids),
        }


def _extract_candidate_symbols(
    portfolio_snapshot: Mapping[str, Any],
    symbols: Sequence[str] | None = None,
) -> list[str]:
    """Extract ordered, deduplicated uppercase ticker symbols from inputs."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        cleaned = raw.strip().upper()
        if cleaned and _TICKER_RE.match(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    if symbols is not None:
        for sym in symbols:
            _add(sym)

    for key in ("symbols", "watchlist", "candidates", "tickers"):
        val = portfolio_snapshot.get(key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
            for item in val:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, Mapping):
                    _add(item.get("symbol") or item.get("ticker"))

    positions = portfolio_snapshot.get("positions")
    if isinstance(positions, Sequence) and not isinstance(positions, (str, bytes)):
        for pos in positions:
            if isinstance(pos, Mapping):
                _add(pos.get("symbol") or pos.get("ticker"))

    return found


def _resolve_memo_symbol(memo: InvestmentMemo) -> str:
    """Resolve a concrete ticker symbol for research queries on a memo."""
    if memo.symbol:
        return memo.symbol
    universe = memo.trade_params.get("universe")
    if isinstance(universe, Sequence) and not isinstance(universe, (str, bytes)):
        for item in universe:
            if isinstance(item, str):
                cleaned = item.strip().upper()
                if _TICKER_RE.match(cleaned):
                    return cleaned
    return _DEFAULT_FALLBACK_SYMBOL


def _merge_packets(primary: ResearchPacket, secondary: ResearchPacket) -> ResearchPacket:
    """Combine citations, data, and errors from two research packets."""
    merged_data = dict(primary.data)
    for key, val in secondary.data.items():
        merged_data[key if key not in merged_data else f"{secondary.desk_id}_{key}"] = val
    return ResearchPacket(
        desk_id=primary.desk_id,
        symbol=primary.symbol or secondary.symbol,
        citations=list(primary.citations) + list(secondary.citations),
        data=merged_data,
        errors=list(primary.errors) + list(secondary.errors),
    )


def _memo_from_store_row(
    thread: Mapping[str, Any],
    revision: Mapping[str, Any],
    citations: Sequence[Mapping[str, Any]],
) -> InvestmentMemo:
    """Reconstruct an InvestmentMemo domain object from persisted store rows."""
    rev_id = revision["revision_id"]
    rev_citations = [
        {
            "tool": c["tool"],
            "symbol": c.get("symbol"),
            "captured_at": c.get("captured_at"),
            "key_metrics": c.get("key_metrics") or {},
            "summary": c.get("summary") or "",
        }
        for c in citations
        if c.get("revision_id") == rev_id and c.get("reply_id") is None
    ]
    return InvestmentMemo(
        memo_kind=revision["memo_kind"],
        version_num=int(revision["version_num"]),
        desk_id=revision["desk_id"],
        title=thread["title"],
        symbol=thread.get("symbol"),
        thesis=revision["thesis"],
        evidence=revision["evidence"],
        trade_params=revision["trade_params"],
        bear_case=revision["bear_case"],
        citations=rev_citations,
        changes_summary=revision.get("changes_summary"),
    )


def _reply_from_store_row(
    reply_row: Mapping[str, Any],
    citations: Sequence[Mapping[str, Any]],
) -> RedTeamReply:
    """Reconstruct a RedTeamReply domain object from a persisted store row."""
    reply_id = reply_row["reply_id"]
    reply_citations = [
        {
            "tool": c["tool"],
            "symbol": c.get("symbol"),
            "captured_at": c.get("captured_at"),
            "key_metrics": c.get("key_metrics") or {},
            "summary": c.get("summary") or "",
        }
        for c in citations
        if c.get("reply_id") == reply_id
    ]
    raw_gaps = reply_row.get("gaps")
    gaps = list(raw_gaps) if isinstance(raw_gaps, list) else []
    confidence = reply_row.get("confidence")
    return RedTeamReply(
        desk_id=reply_row["desk_id"],
        verdict=reply_row["verdict"],
        confidence=float(confidence) if confidence is not None else 0.5,
        rationale=reply_row.get("rationale") or "No rationale recorded.",
        gaps=gaps,
        citations=reply_citations,
    )


class InvestmentCommitteeEngine:
    """Multi-Round Investment Committee deliberation engine for Trading Council v3.

    Parameters
    ----------
    desk_registry:
        Registry providing core desks and dynamic specialist selection.
    router:
        ProviderPoolRouter handling diversity-first routing and same-provider
        subagent failover.
    research_toolkit:
        ResearchToolkit wrapping read-only Robinhood MCP research helpers.
    store:
        CouncilStore (SQLite or Postgres) persisting threads, revisions,
        replies, citations, desk_runs, and ic_memory.
    max_rounds:
        Maximum IC deliberation rounds per thread (default ``3``, bounded to
        ``1..MAX_VERSION_NUM``).
    reject_spoofed_desk_id:
        When ``True``, reject LLM payloads that claim a different ``desk_id``
        instead of overwriting with the authoritative desk ID.
    """

    def __init__(
        self,
        *,
        desk_registry: DeskRegistry,
        router: ProviderPoolRouter,
        research_toolkit: ResearchToolkit,
        store: CouncilStore,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        reject_spoofed_desk_id: bool = False,
    ) -> None:
        if (
            isinstance(max_rounds, bool)
            or not isinstance(max_rounds, int)
            or max_rounds < 1
            or max_rounds > MAX_VERSION_NUM
        ):
            raise ValueError(
                f"max_rounds must be an integer between 1 and {MAX_VERSION_NUM}, got {max_rounds!r}"
            )
        self.desk_registry = desk_registry
        self.router = router
        self.research_toolkit = research_toolkit
        self.store = store
        self.max_rounds = max_rounds
        self.reject_spoofed_desk_id = bool(reject_spoofed_desk_id)
        self._thread_specialists: dict[str, tuple[str, ...]] = {}

    # ------------------------------------------------------------------
    # Desk resolution & specialist spawning helpers
    # ------------------------------------------------------------------

    def _resolve_desk_spec(self, desk: DeskSpec | str) -> DeskSpec:
        if isinstance(desk, DeskSpec):
            return desk
        return self.desk_registry.get(desk)

    def select_specialists_for_memo(self, memo: InvestmentMemo) -> list[DeskSpec]:
        """Dynamically select specialist desks relevant to an InvestmentMemo."""
        context_parts: list[str] = [
            memo.title,
            memo.thesis,
            memo.bear_case,
            json.dumps(memo.evidence, sort_keys=True, default=str),
            json.dumps(memo.trade_params, sort_keys=True, default=str),
        ]
        if memo.symbol:
            context_parts.append(memo.symbol)
        asset_type = memo.trade_params.get("asset_type")
        return self.desk_registry.select_specialists(
            "\n".join(context_parts),
            asset_type=asset_type if isinstance(asset_type, str) else None,
            kind=memo.memo_kind,
        )

    def _resolve_peer_desks(
        self,
        *,
        thread_id: str,
        originating_desk: str,
        memo: InvestmentMemo,
        peer_desks: Sequence[DeskSpec | str] | None = None,
    ) -> list[DeskSpec]:
        """Build the ordered, deduplicated peer desk panel excluding the originator."""
        specs: list[DeskSpec] = []
        seen: set[str] = {originating_desk}

        def _append(spec: DeskSpec) -> None:
            if spec.desk_id not in seen:
                seen.add(spec.desk_id)
                specs.append(spec)

        if peer_desks is not None:
            for item in peer_desks:
                _append(self._resolve_desk_spec(item))
            return specs

        for core in self.desk_registry.list_core_desks():
            _append(core)

        for cached_id in self._thread_specialists.get(thread_id, ()):
            try:
                _append(self.desk_registry.get(cached_id))
            except KeyError:
                continue

        for specialist in self.select_specialists_for_memo(memo):
            _append(specialist)

        return specs

    # ------------------------------------------------------------------
    # Research packet gathering helpers
    # ------------------------------------------------------------------

    def _gather_origination_packet(
        self,
        desk: DeskSpec,
        candidate_symbols: Sequence[str],
    ) -> ResearchPacket:
        """Gather a desk-aligned deep research packet for Stage 1 origination."""
        primary_symbol = candidate_symbols[0] if candidate_symbols else None
        if primary_symbol is None:
            scan_packet = self.research_toolkit.run_scanner_packet(desk_id=desk.desk_id)
            top_syms: list[str] = []
            for cit in scan_packet.citations:
                raw_top = cit.key_metrics.get("top_symbols")
                if isinstance(raw_top, list):
                    top_syms.extend(str(s).strip().upper() for s in raw_top if s)
            if not top_syms:
                return scan_packet
            candidate_symbols = top_syms
            primary_symbol = top_syms[0]

        if desk.desk_id == "fundamental_balance_sheet":
            return self.research_toolkit.gather_fundamental_packet(primary_symbol)
        if desk.desk_id == "quant_technicals":
            return self.research_toolkit.gather_technical_packet(primary_symbol)
        if desk.desk_id == "macro_catalyst":
            return self.research_toolkit.gather_macro_catalyst_packet(
                list(candidate_symbols[:5])
            )
        if desk.desk_id == "risk_red_team":
            return self.research_toolkit.gather_red_team_packet(
                primary_symbol, focus="all"
            )
        if desk.desk_id == "options_structure":
            return self.research_toolkit.gather_options_packet(primary_symbol)
        return self.research_toolkit.gather_fundamental_packet(primary_symbol)

    def _gather_peer_counter_packet(
        self,
        peer_desk: DeskSpec,
        memo: InvestmentMemo,
    ) -> ResearchPacket:
        """Gather independent counter-evidence for a peer red-team desk."""
        target_symbol = _resolve_memo_symbol(memo)
        focus = _DESK_RED_TEAM_FOCUS.get(peer_desk.desk_id, "all")
        packet = self.research_toolkit.gather_red_team_packet(
            target_symbol, focus=focus
        )
        if peer_desk.desk_id == "options_structure":
            options_packet = self.research_toolkit.gather_options_packet(target_symbol)
            return _merge_packets(packet, options_packet)
        return packet

    def _gather_followup_packet(
        self,
        originating_desk: DeskSpec,
        memo: InvestmentMemo,
        open_gaps: Sequence[str],
    ) -> ResearchPacket:
        """Gather targeted follow-up research addressing open REVISE gaps."""
        target_symbol = _resolve_memo_symbol(memo)
        gaps_text = " ".join(open_gaps).lower()

        packets: list[ResearchPacket] = []
        if any(kw in gaps_text for kw in _GAP_OPTIONS_KEYWORDS):
            packets.append(self.research_toolkit.gather_options_packet(target_symbol))
        if any(kw in gaps_text for kw in _GAP_FUNDAMENTAL_KEYWORDS):
            packets.append(
                self.research_toolkit.gather_fundamental_packet(target_symbol)
            )
        if any(kw in gaps_text for kw in _GAP_TECHNICAL_KEYWORDS):
            packets.append(self.research_toolkit.gather_technical_packet(target_symbol))
        if any(kw in gaps_text for kw in _GAP_MACRO_KEYWORDS):
            packets.append(
                self.research_toolkit.gather_macro_catalyst_packet([target_symbol])
            )

        if not packets:
            packets.append(
                self.research_toolkit.gather_red_team_packet(target_symbol, focus="all")
            )

        merged = packets[0]
        for extra in packets[1:]:
            merged = _merge_packets(merged, extra)
        return merged

    # ------------------------------------------------------------------
    # Store persistence helpers
    # ------------------------------------------------------------------

    def _persist_desk_run(
        self,
        *,
        thread_id: str,
        round_num: int,
        record: DeskRunRecord,
    ) -> str:
        provider_label = (
            record.physical_provider
            or (record.attempt_providers[-1] if record.attempt_providers else "none")
        )
        return self.store.save_desk_run(
            thread_id,
            round_num,
            record.logical_desk,
            provider_label,
            failover_from=record.failover_from,
            failover_reason=record.failover_reason,
            is_same_provider_subagent=record.is_same_provider_subagent,
            status=record.status,
            latency_ms=int(round(record.latency_ms)),
        )

    def _persist_citations(
        self,
        *,
        thread_id: str,
        packet_citations: Sequence[ResearchCitation],
        declared_citations: Sequence[Mapping[str, Any]],
        revision_id: str | None = None,
        reply_id: str | None = None,
        fallback_symbol: str | None = None,
    ) -> int:
        saved = 0
        seen_keys: set[tuple[str, str, str]] = set()

        for cit in packet_citations:
            sym = cit.symbol or fallback_symbol
            dedupe_key = (cit.tool, sym or "", cit.summary)
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            self.store.save_research_citation(
                thread_id,
                cit.tool,
                revision_id=revision_id,
                reply_id=reply_id,
                symbol=sym,
                captured_at=cit.captured_at,
                key_metrics=cit.key_metrics,
                summary=cit.summary,
            )
            saved += 1

        for raw in declared_citations:
            if not isinstance(raw, Mapping):
                continue
            tool = str(raw.get("tool") or raw.get("source") or "desk_citation").strip()
            if not tool:
                tool = "desk_citation"
            sym = raw.get("symbol") or fallback_symbol
            sym_str = str(sym).strip().upper() if isinstance(sym, str) and sym.strip() else None
            summary_raw = raw.get("summary") or raw.get("claim") or raw.get("ref") or ""
            summary = str(summary_raw).strip() or None
            dedupe_key = (tool, sym_str or "", summary or "")
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            raw_metrics = raw.get("key_metrics")
            if isinstance(raw_metrics, Mapping):
                key_metrics: Any = dict(raw_metrics)
            else:
                extras = {
                    k: v
                    for k, v in raw.items()
                    if k not in ("tool", "symbol", "captured_at", "summary")
                }
                key_metrics = extras or None
            captured_at = raw.get("captured_at")
            self.store.save_research_citation(
                thread_id,
                tool,
                revision_id=revision_id,
                reply_id=reply_id,
                symbol=sym_str,
                captured_at=str(captured_at) if isinstance(captured_at, str) and captured_at.strip() else None,
                key_metrics=key_metrics,
                summary=summary,
            )
            saved += 1

        return saved

    def _record_killed_memory(
        self,
        *,
        thread_id: str,
        memo: InvestmentMemo,
        round_num: int,
        evaluation: RoundEvaluation | None = None,
        reason: str | None = None,
    ) -> str:
        """Record a concise institutional memory entry when a thread is KILLED."""
        if reason is not None:
            summary = (
                f"Thread {memo.title!r} ({memo.desk_id}) killed at round {round_num}: "
                f"{reason}"
            )
            lessons = [reason]
        elif evaluation is not None:
            if evaluation.rejects * 2 > evaluation.eligible_voters and evaluation.eligible_voters > 0:
                kill_cause = (
                    f"REJECT majority ({evaluation.rejects}/{evaluation.eligible_voters} peers)"
                )
            elif round_num >= self.max_rounds:
                kill_cause = (
                    f"max {self.max_rounds} rounds exhausted without >=2/3 consensus "
                    f"({evaluation.approvals}/{evaluation.eligible_voters} approvals)"
                )
            else:
                kill_cause = (
                    f"no viable path to consensus "
                    f"({evaluation.approvals} approve, {evaluation.revises} revise, "
                    f"{evaluation.rejects} reject of {evaluation.eligible_voters} peers)"
                )
            summary = (
                f"Thread {memo.title!r} ({memo.desk_id}) killed at round {round_num}: "
                f"{kill_cause}."
            )
            lessons = list(evaluation.open_gaps) or [kill_cause]
        else:
            summary = f"Thread {memo.title!r} ({memo.desk_id}) killed at round {round_num}."
            lessons = ["Thread terminated without IC consensus."]

        tags = [memo.memo_kind, memo.desk_id, "killed", f"round_{round_num}"]
        strategy_name = memo.title if memo.memo_kind == "strategy" else None
        return self.store.save_ic_memory(
            outcome="KILLED",
            summary=summary,
            thread_id=thread_id,
            symbol=memo.symbol,
            strategy_name=strategy_name,
            lessons=lessons,
            tags=tags,
        )

    # ------------------------------------------------------------------
    # v3.1 Subscription & Event Queue helpers
    # ------------------------------------------------------------------

    def subscribe_thread_desks(
        self,
        thread_id: str,
        *,
        originating_desk: str,
        peer_desks: Sequence[str],
        specialist_desks: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Subscribe author, core peer, and specialist desks to a research thread."""
        author_id = (
            originating_desk.desk_id
            if isinstance(originating_desk, DeskSpec)
            else str(originating_desk).strip()
        )
        entries: list[tuple[str, str]] = [(author_id, "author")]
        seen: set[str] = {author_id}

        for raw in peer_desks:
            desk_id = raw.desk_id if isinstance(raw, DeskSpec) else str(raw).strip()
            if desk_id and desk_id not in seen:
                seen.add(desk_id)
                entries.append((desk_id, "peer"))

        for raw in specialist_desks:
            desk_id = raw.desk_id if isinstance(raw, DeskSpec) else str(raw).strip()
            if desk_id and desk_id not in seen:
                seen.add(desk_id)
                entries.append((desk_id, "specialist"))

        return self.store.subscribe_desks_to_thread(thread_id, entries)

    def emit_memo_posted_events(
        self,
        *,
        thread_id: str,
        round_num: int,
        revision_id: str,
        peer_desks: Sequence[str],
    ) -> list[str]:
        """Enqueue one idempotent ``memo_posted`` event per peer desk for ``round_num``."""
        enqueued_ids: list[str] = []
        seen: set[str] = set()
        for raw in peer_desks:
            desk_id = raw.desk_id if isinstance(raw, DeskSpec) else str(raw).strip()
            if not desk_id or desk_id in seen:
                continue
            seen.add(desk_id)
            dedup_key = f"{thread_id}:r{round_num}:{desk_id}:memo_posted"
            event_id = self.store.enqueue_thread_event(
                thread_id=thread_id,
                event_type="memo_posted",
                target_desk_id=desk_id,
                round_num=round_num,
                payload={"revision_id": revision_id, "round_num": round_num},
                dedup_key=dedup_key,
            )
            if event_id is not None:
                enqueued_ids.append(event_id)
        return enqueued_ids

    # ------------------------------------------------------------------
    # Stage 1: Origination
    # ------------------------------------------------------------------

    def run_origination(
        self,
        portfolio_snapshot: Mapping[str, Any],
        *,
        symbols: Sequence[str] | None = None,
        desks: Sequence[DeskSpec | str] | None = None,
        session_id: str | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        ic_memory_limit: int = 20,
        timeout_seconds: float | None = None,
        emit_events: bool = True,
    ) -> OriginationResult:
        """Stage 1: originate Memo v1 threads across active core desks."""
        active_desks = (
            [self._resolve_desk_spec(d) for d in desks]
            if desks is not None
            else self.desk_registry.list_core_desks()
        )
        if not active_desks:
            return OriginationResult(threads=(), failed_desks=(), ic_memory_count=0)

        ic_memory = self.store.query_ic_memory(limit=ic_memory_limit)
        candidate_symbols = _extract_candidate_symbols(portfolio_snapshot, symbols)

        assignments = self.router.assign_desks(
            active_desks,
            run_date=run_date,
            seed=seed,
        )
        used_providers: set[str] = set()
        originated: list[OriginatedThreadResult] = []
        failed_desks: list[DeskRunRecord] = []

        for desk in active_desks:
            packet = self._gather_origination_packet(desk, candidate_symbols)
            prompt = build_origination_prompt(
                desk,
                portfolio_snapshot,
                ic_memory,
                packet.format_for_prompt(),
            )
            record = self.router.run_desk(
                desk,
                prompt,
                assigned_provider=assignments[desk.desk_id],
                run_date=run_date,
                seed=seed,
                parser=lambda raw, d=desk.desk_id: parse_investment_memo(
                    raw,
                    desk_id=d,
                    version_num=1,
                    reject_spoofed_desk_id=self.reject_spoofed_desk_id,
                ),
                timeout_seconds=timeout_seconds,
                active_providers=used_providers,
            )
            if record.status == "ok" and record.physical_provider is not None:
                used_providers.add(record.physical_provider)

            if record.status != "ok" or not isinstance(record.parsed_payload, InvestmentMemo):
                failed_desks.append(record)
                continue

            memo: InvestmentMemo = record.parsed_payload
            thread_id = self.store.create_thread(
                title=memo.title,
                originating_desk=memo.desk_id,
                memo_kind=memo.memo_kind,
                symbol=memo.symbol,
                session_id=session_id,
                status="OPEN",
                current_round=1,
            )
            revision_id = self.store.save_memo_revision(
                thread_id,
                version_num=memo.version_num,
                desk_id=memo.desk_id,
                thesis=memo.thesis,
                memo_kind=memo.memo_kind,
                evidence=memo.evidence,
                trade_params=memo.trade_params,
                bear_case=memo.bear_case,
                changes_summary=memo.changes_summary,
                update_thread=True,
            )
            citations_saved = self._persist_citations(
                thread_id=thread_id,
                packet_citations=packet.citations,
                declared_citations=memo.citations,
                revision_id=revision_id,
                fallback_symbol=memo.symbol,
            )
            self._persist_desk_run(
                thread_id=thread_id,
                round_num=1,
                record=record,
            )

            specialists = self.select_specialists_for_memo(memo)
            specialist_ids = tuple(
                s.desk_id for s in specialists if s.desk_id != memo.desk_id
            )
            if specialist_ids:
                self._thread_specialists[thread_id] = specialist_ids

            core_peer_ids = [
                d.desk_id
                for d in self.desk_registry.list_core_desks()
                if d.desk_id != memo.desk_id
            ]
            self.subscribe_thread_desks(
                thread_id,
                originating_desk=memo.desk_id,
                peer_desks=core_peer_ids,
                specialist_desks=specialist_ids,
            )
            if emit_events:
                self.emit_memo_posted_events(
                    thread_id=thread_id,
                    round_num=1,
                    revision_id=revision_id,
                    peer_desks=[*core_peer_ids, *specialist_ids],
                )

            originated.append(
                OriginatedThreadResult(
                    thread_id=thread_id,
                    revision_id=revision_id,
                    memo=memo,
                    desk_run=record,
                    specialist_desks=specialist_ids,
                    citations_saved=citations_saved,
                )
            )

        return OriginationResult(
            threads=tuple(originated),
            failed_desks=tuple(failed_desks),
            ic_memory_count=len(ic_memory),
        )

    # ------------------------------------------------------------------
    # Stage 2: Adversarial Peer Red-Team Round
    # ------------------------------------------------------------------

    def run_red_team_round(
        self,
        thread_id: str,
        *,
        round_num: int | None = None,
        peer_desks: Sequence[DeskSpec | str] | None = None,
        memo: InvestmentMemo | None = None,
        revision_id: str | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        timeout_seconds: float | None = None,
    ) -> RedTeamRoundResult:
        """Stage 2: run one independent peer red-team round and evaluate consensus."""
        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        revisions = detail.get("revisions") or []
        if memo is None or revision_id is None:
            if not revisions:
                raise ValueError(f"Thread {thread_id!r} has no persisted memo revisions")
            if revision_id is not None:
                target_rev = next(
                    (r for r in revisions if r.get("revision_id") == revision_id),
                    None,
                )
                if target_rev is None:
                    raise KeyError(
                        f"Unknown revision_id {revision_id!r} for thread {thread_id!r}"
                    )
            else:
                target_rev = revisions[-1]
                revision_id = target_rev["revision_id"]
            if memo is None:
                memo = _memo_from_store_row(
                    detail, target_rev, detail.get("citations") or []
                )

        effective_round = (
            round_num if round_num is not None else int(detail.get("current_round") or 1)
        )
        originating_desk = detail["originating_desk"]

        peer_specs = self._resolve_peer_desks(
            thread_id=thread_id,
            originating_desk=originating_desk,
            memo=memo,
            peer_desks=peer_desks,
        )
        round_seed = (
            f"{seed}:{thread_id}:r{effective_round}"
            if seed is not None
            else f"{thread_id}:r{effective_round}"
        )
        assignments = self.router.assign_desks(
            peer_specs,
            run_date=run_date,
            seed=round_seed,
        )
        used_providers: set[str] = set()
        replies: list[RedTeamReply] = []
        desk_runs: list[DeskRunRecord] = []
        total_citations = 0

        for peer in peer_specs:
            counter_packet = self._gather_peer_counter_packet(peer, memo)
            prompt = build_red_team_prompt(
                peer,
                memo,
                counter_packet.format_for_prompt(),
            )
            record = self.router.run_desk(
                peer,
                prompt,
                assigned_provider=assignments[peer.desk_id],
                run_date=run_date,
                seed=round_seed,
                parser=lambda raw, d=peer.desk_id: parse_red_team_reply(
                    raw,
                    desk_id=d,
                    reject_spoofed_desk_id=self.reject_spoofed_desk_id,
                ),
                timeout_seconds=timeout_seconds,
                active_providers=used_providers,
            )
            desk_runs.append(record)
            self._persist_desk_run(
                thread_id=thread_id,
                round_num=effective_round,
                record=record,
            )

            if record.status == "ok" and record.physical_provider is not None:
                used_providers.add(record.physical_provider)

            if record.status != "ok" or not isinstance(record.parsed_payload, RedTeamReply):
                continue

            reply: RedTeamReply = record.parsed_payload
            replies.append(reply)
            reply_id = self.store.save_thread_reply(
                thread_id,
                effective_round,
                reply.desk_id,
                reply.verdict,
                revision_id=revision_id,
                confidence=reply.confidence,
                rationale=reply.rationale,
                gaps=reply.gaps,
            )
            total_citations += self._persist_citations(
                thread_id=thread_id,
                packet_citations=counter_packet.citations,
                declared_citations=reply.citations,
                revision_id=revision_id,
                reply_id=reply_id,
                fallback_symbol=memo.symbol,
            )

        evaluation = evaluate_round_consensus(
            replies,
            originating_desk=originating_desk,
            round_num=effective_round,
            max_rounds=self.max_rounds,
            eligible_desks=[p.desk_id for p in peer_specs],
        )
        self.store.update_thread_status(
            thread_id,
            evaluation.next_status,
            current_round=effective_round,
            latest_revision_id=revision_id,
        )

        memory_id: str | None = None
        if evaluation.next_status == "KILLED":
            memory_id = self._record_killed_memory(
                thread_id=thread_id,
                memo=memo,
                round_num=effective_round,
                evaluation=evaluation,
            )

        return RedTeamRoundResult(
            thread_id=thread_id,
            round_num=effective_round,
            revision_id=revision_id,
            peer_desks=tuple(p.desk_id for p in peer_specs),
            replies=tuple(replies),
            desk_runs=tuple(desk_runs),
            evaluation=evaluation,
            citations_saved=total_citations,
            memory_id=memory_id,
        )

    # ------------------------------------------------------------------
    # v3.1 Single-Desk Event-Driven Hooks
    # ------------------------------------------------------------------

    def run_single_peer_reply(
        self,
        *,
        thread_id: str,
        round_num: int,
        desk_id: str,
        revision_id: str | None = None,
        portfolio_snapshot: Mapping[str, Any] | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run one peer desk's red-team review and evaluate round consensus if complete."""
        _ = portfolio_snapshot
        if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 1:
            raise ValueError(f"round_num must be an integer >= 1, got {round_num!r}")

        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        terminal_statuses = ("KILLED", "EXECUTED", "CONSENSUS_APPROVED")
        status = detail["status"]
        current_round = int(detail.get("current_round") or 1)
        if status in terminal_statuses:
            return {
                "reply": None,
                "reply_id": None,
                "desk_run": None,
                "citations_saved": 0,
                "round_complete": False,
                "evaluation": None,
                "memory_id": None,
                "skipped": True,
                "reason": f"terminal_status:{status}",
            }
        if round_num < current_round:
            return {
                "reply": None,
                "reply_id": None,
                "desk_run": None,
                "citations_saved": 0,
                "round_complete": False,
                "evaluation": None,
                "memory_id": None,
                "skipped": True,
                "reason": f"stale_round:{round_num}<{current_round}",
            }

        revisions = detail.get("revisions") or []
        if not revisions:
            raise ValueError(f"Thread {thread_id!r} has no persisted memo revisions")

        if revision_id is not None:
            target_rev = next(
                (r for r in revisions if r.get("revision_id") == revision_id),
                None,
            )
            if target_rev is None:
                raise KeyError(
                    f"Unknown revision_id {revision_id!r} for thread {thread_id!r}"
                )
        else:
            target_rev = revisions[-1]
            revision_id = target_rev["revision_id"]

        memo = _memo_from_store_row(detail, target_rev, detail.get("citations") or [])
        peer_spec = self._resolve_desk_spec(desk_id)
        originating_desk = detail["originating_desk"]
        if peer_spec.desk_id == originating_desk:
            raise ValueError(
                f"Originating desk {originating_desk!r} cannot submit a peer reply on its own thread"
            )

        used_providers = {
            dr["physical_provider"]
            for dr in (detail.get("desk_runs") or [])
            if int(dr.get("round_num") or 0) == round_num
            and dr.get("status") == "ok"
            and dr.get("physical_provider")
        }

        counter_packet = self._gather_peer_counter_packet(peer_spec, memo)
        prompt = build_red_team_prompt(
            peer_spec,
            memo,
            counter_packet.format_for_prompt(),
        )
        reply_seed = (
            f"{seed}:{thread_id}:r{round_num}:{peer_spec.desk_id}"
            if seed is not None
            else f"{thread_id}:r{round_num}:{peer_spec.desk_id}"
        )
        record = self.router.run_desk(
            peer_spec,
            prompt,
            run_date=run_date,
            seed=reply_seed,
            parser=lambda raw, d=peer_spec.desk_id: parse_red_team_reply(
                raw,
                desk_id=d,
                reject_spoofed_desk_id=self.reject_spoofed_desk_id,
            ),
            timeout_seconds=timeout_seconds,
            active_providers=used_providers,
        )
        self._persist_desk_run(
            thread_id=thread_id,
            round_num=round_num,
            record=record,
        )

        reply: RedTeamReply | None = None
        reply_id: str | None = None
        citations_saved = 0
        if record.status == "ok" and isinstance(record.parsed_payload, RedTeamReply):
            reply = record.parsed_payload
            reply_id = self.store.save_thread_reply(
                thread_id,
                round_num,
                reply.desk_id,
                reply.verdict,
                revision_id=revision_id,
                confidence=reply.confidence,
                rationale=reply.rationale,
                gaps=reply.gaps,
            )
            citations_saved = self._persist_citations(
                thread_id=thread_id,
                packet_citations=counter_packet.citations,
                declared_citations=reply.citations,
                revision_id=revision_id,
                reply_id=reply_id,
                fallback_symbol=memo.symbol,
            )

        updated_detail = self.store.get_thread_detail(thread_id)
        if updated_detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        updated_status = updated_detail["status"]
        updated_round = int(updated_detail.get("current_round") or 1)
        if updated_status in terminal_statuses:
            return {
                "reply": reply,
                "reply_id": reply_id,
                "desk_run": record,
                "citations_saved": citations_saved,
                "round_complete": False,
                "evaluation": None,
                "memory_id": None,
                "skipped": True,
                "reason": f"terminal_status:{updated_status}",
            }
        if round_num < updated_round:
            return {
                "reply": reply,
                "reply_id": reply_id,
                "desk_run": record,
                "citations_saved": citations_saved,
                "round_complete": False,
                "evaluation": None,
                "memory_id": None,
                "skipped": True,
                "reason": f"stale_round:{round_num}<{updated_round}",
            }

        subscriptions = updated_detail.get("subscriptions") or []
        subscribed_peer_ids = [
            s["desk_id"]
            for s in subscriptions
            if s.get("role") in ("peer", "specialist") and s.get("desk_id") != originating_desk
        ]
        if not subscribed_peer_ids:
            subscribed_peer_ids = [
                p.desk_id
                for p in self._resolve_peer_desks(
                    thread_id=thread_id,
                    originating_desk=originating_desk,
                    memo=memo,
                )
            ]

        subscribed_peer_set = set(subscribed_peer_ids)
        all_citations = updated_detail.get("citations") or []
        round_reply_rows = [
            r
            for r in (updated_detail.get("replies") or [])
            if int(r.get("round_num") or 0) == round_num
            and r.get("desk_id") in subscribed_peer_set
        ]
        replied_desks = {r["desk_id"] for r in round_reply_rows}
        round_complete = bool(subscribed_peer_ids) and subscribed_peer_set.issubset(replied_desks)

        evaluation: RoundEvaluation | None = None
        memory_id: str | None = None
        if round_complete:
            round_replies = [
                _reply_from_store_row(r, all_citations) for r in round_reply_rows
            ]
            evaluation = evaluate_round_consensus(
                round_replies,
                originating_desk=originating_desk,
                round_num=round_num,
                max_rounds=self.max_rounds,
                eligible_desks=subscribed_peer_ids,
            )
            self.store.update_thread_status(
                thread_id,
                evaluation.next_status,
                current_round=round_num,
                latest_revision_id=revision_id,
            )
            if evaluation.next_status == "KILLED":
                memory_id = self._record_killed_memory(
                    thread_id=thread_id,
                    memo=memo,
                    round_num=round_num,
                    evaluation=evaluation,
                )

        return {
            "reply": reply,
            "reply_id": reply_id,
            "desk_run": record,
            "citations_saved": citations_saved,
            "round_complete": round_complete,
            "evaluation": evaluation,
            "memory_id": memory_id,
        }

    def run_single_revision(
        self,
        *,
        thread_id: str,
        portfolio_snapshot: Mapping[str, Any] | None = None,
        trigger_reason: str = "revision_requested",
        cio_challenge_body: str | None = None,
        emit_events: bool = True,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run one targeted memo revision (v+1) for the originating desk and emit next-round events."""
        _ = portfolio_snapshot
        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        status = detail["status"]
        current_round = int(detail.get("current_round") or 1)
        if status in ("KILLED", "EXECUTED"):
            return {
                "revised": False,
                "reason": f"terminal_status:{status}",
                "thread_id": thread_id,
                "current_round": current_round,
            }
        if current_round >= self.max_rounds:
            return {
                "revised": False,
                "reason": "max_rounds_reached",
                "thread_id": thread_id,
                "current_round": current_round,
            }

        revisions = detail.get("revisions") or []
        if not revisions:
            raise ValueError(f"Thread {thread_id!r} has no persisted memo revisions")

        latest_rev = revisions[-1]
        all_citations = detail.get("citations") or []
        prior_memo = _memo_from_store_row(detail, latest_rev, all_citations)
        if prior_memo.version_num >= MAX_VERSION_NUM:
            return {
                "revised": False,
                "reason": "max_rounds_reached",
                "thread_id": thread_id,
                "current_round": current_round,
            }

        round_reply_rows = [
            r
            for r in (detail.get("replies") or [])
            if int(r.get("round_num") or 0) == current_round
            and r.get("verdict") == "REVISE"
        ]
        revise_replies: list[RedTeamReply | dict[str, Any]] = [
            _reply_from_store_row(r, all_citations) for r in round_reply_rows
        ]
        open_gaps: list[str] = []
        seen_gaps: set[str] = set()
        for reply in revise_replies:
            if isinstance(reply, RedTeamReply):
                for gap in reply.gaps:
                    if gap not in seen_gaps:
                        seen_gaps.add(gap)
                        open_gaps.append(gap)

        cio_text = cio_challenge_body.strip() if isinstance(cio_challenge_body, str) else ""
        if cio_text:
            if cio_text not in seen_gaps:
                seen_gaps.add(cio_text)
                open_gaps.append(cio_text)
            revise_replies.append(
                {
                    "desk_id": "cio",
                    "verdict": "REVISE",
                    "confidence": 1.0,
                    "rationale": f"CIO Challenge ({trigger_reason}): {cio_text}",
                    "gaps": [cio_text],
                    "citations": [],
                }
            )

        next_round = current_round + 1
        next_version = prior_memo.version_num + 1
        originating_spec = self._resolve_desk_spec(detail["originating_desk"])

        followup_packet = self._gather_followup_packet(
            originating_spec,
            prior_memo,
            open_gaps,
        )
        revision_prompt = build_revision_prompt(
            originating_spec,
            prior_memo,
            revise_replies,
            followup_packet.format_for_prompt(),
        )
        rev_seed = (
            f"{seed}:{thread_id}:rev{next_version}"
            if seed is not None
            else f"{thread_id}:rev{next_version}"
        )
        rev_record = self.router.run_desk(
            originating_spec,
            revision_prompt,
            run_date=run_date,
            seed=rev_seed,
            parser=lambda raw, d=originating_spec.desk_id, v=next_version: parse_investment_memo(
                raw,
                desk_id=d,
                version_num=v,
                reject_spoofed_desk_id=self.reject_spoofed_desk_id,
            ),
            timeout_seconds=timeout_seconds,
        )
        self._persist_desk_run(
            thread_id=thread_id,
            round_num=next_round,
            record=rev_record,
        )

        if rev_record.status != "ok" or not isinstance(
            rev_record.parsed_payload, InvestmentMemo
        ):
            fail_reason = (
                rev_record.error
                or f"Originating desk {originating_spec.desk_id!r} failed to produce Memo v{next_version}"
            )
            self.store.update_thread_status(
                thread_id,
                "KILLED",
                current_round=next_round,
            )
            memory_id = self._record_killed_memory(
                thread_id=thread_id,
                memo=prior_memo,
                round_num=next_round,
                reason=fail_reason,
            )
            return {
                "revised": False,
                "reason": fail_reason,
                "thread_id": thread_id,
                "round_num": next_round,
                "desk_run": rev_record,
                "memory_id": memory_id,
                "emitted_event_ids": [],
            }

        revised_memo: InvestmentMemo = rev_record.parsed_payload
        new_revision_id = self.store.save_memo_revision(
            thread_id,
            version_num=revised_memo.version_num,
            desk_id=revised_memo.desk_id,
            thesis=revised_memo.thesis,
            memo_kind=revised_memo.memo_kind,
            evidence=revised_memo.evidence,
            trade_params=revised_memo.trade_params,
            bear_case=revised_memo.bear_case,
            changes_summary=revised_memo.changes_summary,
            update_thread=True,
        )
        citations_saved = self._persist_citations(
            thread_id=thread_id,
            packet_citations=followup_packet.citations,
            declared_citations=revised_memo.citations,
            revision_id=new_revision_id,
            fallback_symbol=revised_memo.symbol,
        )
        self.store.update_thread_status(
            thread_id,
            "IN_REVISION",
            current_round=next_round,
            latest_revision_id=new_revision_id,
        )

        new_specialists = [
            spec.desk_id
            for spec in self.select_specialists_for_memo(revised_memo)
            if spec.desk_id != revised_memo.desk_id
        ]
        if new_specialists:
            existing_specialists = list(self._thread_specialists.get(thread_id, ()))
            for spec_id in new_specialists:
                if spec_id not in existing_specialists:
                    existing_specialists.append(spec_id)
            self._thread_specialists[thread_id] = tuple(existing_specialists)
            self.subscribe_thread_desks(
                thread_id,
                originating_desk=originating_spec.desk_id,
                peer_desks=(),
                specialist_desks=new_specialists,
            )

        subscriptions = self.store.list_thread_subscriptions(thread_id)
        subscribed_peer_ids = [
            s["desk_id"]
            for s in subscriptions
            if s.get("role") in ("peer", "specialist")
            and s.get("desk_id") != originating_spec.desk_id
        ]
        if not subscribed_peer_ids:
            subscribed_peer_ids = [
                p.desk_id
                for p in self._resolve_peer_desks(
                    thread_id=thread_id,
                    originating_desk=originating_spec.desk_id,
                    memo=revised_memo,
                )
            ]

        emitted_event_ids: list[str] = []
        if emit_events:
            emitted_event_ids = self.emit_memo_posted_events(
                thread_id=thread_id,
                round_num=next_round,
                revision_id=new_revision_id,
                peer_desks=subscribed_peer_ids,
            )

        return {
            "revised": True,
            "thread_id": thread_id,
            "round_num": next_round,
            "revision_id": new_revision_id,
            "memo": revised_memo,
            "desk_run": rev_record,
            "citations_saved": citations_saved,
            "trigger_reason": trigger_reason,
            "emitted_event_ids": emitted_event_ids,
        }

    # ------------------------------------------------------------------
    # Stage 3: Revision Loop & Full IC Cycle
    # ------------------------------------------------------------------

    def run_revision_loop(
        self,
        thread_id: str,
        *,
        peer_desks: Sequence[DeskSpec | str] | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        timeout_seconds: float | None = None,
    ) -> list[RedTeamRoundResult]:
        """Stage 3: iterate red-team + targeted memo revisions up to max_rounds."""
        detail = self.store.get_thread_detail(thread_id)
        if detail is None:
            raise KeyError(f"Unknown research thread_id: {thread_id!r}")

        status = detail["status"]
        if status in ("CONSENSUS_APPROVED", "EXECUTED", "KILLED"):
            return []

        rounds: list[RedTeamRoundResult] = []
        current_round = int(detail.get("current_round") or 1)

        # If OPEN (no round evaluated yet), run initial red-team round first.
        if status == "OPEN":
            first_result = self.run_red_team_round(
                thread_id,
                round_num=current_round,
                peer_desks=peer_desks,
                run_date=run_date,
                seed=seed,
                timeout_seconds=timeout_seconds,
            )
            rounds.append(first_result)
            status = first_result.evaluation.next_status

        while status == "IN_REVISION" and current_round < self.max_rounds:
            detail = self.store.get_thread_detail(thread_id)
            if detail is None:
                break
            revisions = detail.get("revisions") or []
            if not revisions:
                break
            latest_rev = revisions[-1]
            all_citations = detail.get("citations") or []
            prior_memo = _memo_from_store_row(detail, latest_rev, all_citations)

            if prior_memo.version_num >= MAX_VERSION_NUM:
                fail_reason = (
                    f"Cannot revise Memo v{prior_memo.version_num}: "
                    f"maximum revision version (v{MAX_VERSION_NUM}) already reached."
                )
                self.store.update_thread_status(
                    thread_id,
                    "KILLED",
                    current_round=current_round,
                )
                self._record_killed_memory(
                    thread_id=thread_id,
                    memo=prior_memo,
                    round_num=current_round,
                    reason=fail_reason,
                )
                break

            # Gather REVISE replies from the current round.
            round_reply_rows = [
                r
                for r in (detail.get("replies") or [])
                if int(r.get("round_num") or 0) == current_round
                and r.get("verdict") == "REVISE"
            ]
            revise_replies = [
                _reply_from_store_row(r, all_citations) for r in round_reply_rows
            ]
            open_gaps: list[str] = []
            seen_gaps: set[str] = set()
            for reply in revise_replies:
                for gap in reply.gaps:
                    if gap not in seen_gaps:
                        seen_gaps.add(gap)
                        open_gaps.append(gap)

            next_round = current_round + 1
            next_version = prior_memo.version_num + 1
            originating_spec = self._resolve_desk_spec(detail["originating_desk"])

            followup_packet = self._gather_followup_packet(
                originating_spec,
                prior_memo,
                open_gaps,
            )
            revision_prompt = build_revision_prompt(
                originating_spec,
                prior_memo,
                revise_replies,
                followup_packet.format_for_prompt(),
            )
            rev_seed = (
                f"{seed}:{thread_id}:rev{next_version}"
                if seed is not None
                else f"{thread_id}:rev{next_version}"
            )
            rev_record = self.router.run_desk(
                originating_spec,
                revision_prompt,
                run_date=run_date,
                seed=rev_seed,
                parser=lambda raw, d=originating_spec.desk_id, v=next_version: parse_investment_memo(
                    raw,
                    desk_id=d,
                    version_num=v,
                    reject_spoofed_desk_id=self.reject_spoofed_desk_id,
                ),
                timeout_seconds=timeout_seconds,
            )
            self._persist_desk_run(
                thread_id=thread_id,
                round_num=next_round,
                record=rev_record,
            )

            if rev_record.status != "ok" or not isinstance(
                rev_record.parsed_payload, InvestmentMemo
            ):
                fail_reason = (
                    rev_record.error
                    or f"Originating desk {originating_spec.desk_id!r} failed to produce Memo v{next_version}"
                )
                self.store.update_thread_status(
                    thread_id,
                    "KILLED",
                    current_round=next_round,
                )
                self._record_killed_memory(
                    thread_id=thread_id,
                    memo=prior_memo,
                    round_num=next_round,
                    reason=fail_reason,
                )
                break

            revised_memo: InvestmentMemo = rev_record.parsed_payload
            new_revision_id = self.store.save_memo_revision(
                thread_id,
                version_num=revised_memo.version_num,
                desk_id=revised_memo.desk_id,
                thesis=revised_memo.thesis,
                memo_kind=revised_memo.memo_kind,
                evidence=revised_memo.evidence,
                trade_params=revised_memo.trade_params,
                bear_case=revised_memo.bear_case,
                changes_summary=revised_memo.changes_summary,
                update_thread=True,
            )
            self._persist_citations(
                thread_id=thread_id,
                packet_citations=followup_packet.citations,
                declared_citations=revised_memo.citations,
                revision_id=new_revision_id,
                fallback_symbol=revised_memo.symbol,
            )

            # Update cached specialists if revision introduced new triggers.
            new_specialists = self.select_specialists_for_memo(revised_memo)
            if new_specialists:
                existing = list(self._thread_specialists.get(thread_id, ()))
                for spec in new_specialists:
                    if spec.desk_id != revised_memo.desk_id and spec.desk_id not in existing:
                        existing.append(spec.desk_id)
                self._thread_specialists[thread_id] = tuple(existing)

            round_result = self.run_red_team_round(
                thread_id,
                round_num=next_round,
                peer_desks=peer_desks,
                memo=revised_memo,
                revision_id=new_revision_id,
                run_date=run_date,
                seed=seed,
                timeout_seconds=timeout_seconds,
            )
            rounds.append(round_result)
            current_round = next_round
            status = round_result.evaluation.next_status

        return rounds

    def run_full_ic_cycle(
        self,
        portfolio_snapshot: Mapping[str, Any],
        *,
        symbols: Sequence[str] | None = None,
        desks: Sequence[DeskSpec | str] | None = None,
        session_id: str | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        ic_memory_limit: int = 20,
        timeout_seconds: float | None = None,
    ) -> ICCycleResult:
        """Execute Stage 1 (origination) + Stage 2/3 (red-team & revision loop)."""
        origination = self.run_origination(
            portfolio_snapshot,
            symbols=symbols,
            desks=desks,
            session_id=session_id,
            run_date=run_date,
            seed=seed,
            ic_memory_limit=ic_memory_limit,
            timeout_seconds=timeout_seconds,
            emit_events=False,
        )

        rounds_by_thread: dict[str, list[RedTeamRoundResult]] = {}
        approved: list[str] = []
        killed: list[str] = []
        in_revision: list[str] = []

        for thread_res in origination.threads:
            thread_rounds = self.run_revision_loop(
                thread_res.thread_id,
                run_date=run_date,
                seed=seed,
                timeout_seconds=timeout_seconds,
            )
            rounds_by_thread[thread_res.thread_id] = thread_rounds

            final_detail = self.store.get_thread_detail(thread_res.thread_id)
            final_status = final_detail["status"] if final_detail else "KILLED"
            if final_status == "CONSENSUS_APPROVED":
                approved.append(thread_res.thread_id)
            elif final_status == "KILLED":
                killed.append(thread_res.thread_id)
            else:
                in_revision.append(thread_res.thread_id)

        return ICCycleResult(
            session_id=session_id,
            origination=origination,
            rounds_by_thread=rounds_by_thread,
            approved_thread_ids=tuple(approved),
            killed_thread_ids=tuple(killed),
            in_revision_thread_ids=tuple(in_revision),
        )


def run_ic_pass(
    store: CouncilStore,
    *,
    dry_run: bool = True,
    trigger_source: str = "web_ui",
    run_date: str | None = None,
    session_id: str | None = None,
) -> ICCycleResult:
    """Default entrypoint invoked by the Discussion Board UI ``POST /api/threads/trigger``."""
    from datetime import timezone as _tz

    from src.connectors.portfolio_sync import load_portfolio_snapshot
    from src.connectors.robinhood_mcp import RobinhoodMCPConnector
    from src.deliberation.providers import CLIProviderRunner

    _ = dry_run
    effective_date = run_date or datetime.now(_tz.utc).date().isoformat()
    try:
        snapshot = load_portfolio_snapshot(live_sync=True, fallback_on_error=True)
    except Exception:
        snapshot = {"account": {"equity": 1000.0}, "positions": []}
    snapshot["run_date"] = effective_date
    snapshot["trigger_source"] = trigger_source

    registry = DeskRegistry()
    router = ProviderPoolRouter(
        runner=CLIProviderRunner(extra_args={"codex": ["--skip-git-repo-check"]}),
        registry=registry,
    )
    toolkit = ResearchToolkit(connector=RobinhoodMCPConnector(live_writes_enabled=False))
    engine = InvestmentCommitteeEngine(
        desk_registry=registry,
        router=router,
        research_toolkit=toolkit,
        store=store,
    )
    persisted_sid = store.create_session(
        run_date=effective_date,
        trigger_source=trigger_source,
        snapshot=snapshot,
    )
    try:
        result = engine.run_full_ic_cycle(
            snapshot,
            session_id=persisted_sid,
            run_date=effective_date,
        )
        store.complete_session(
            persisted_sid,
            status="completed",
            summary=(
                f"v3 IC cycle: originated={len(result.origination.threads)}, "
                f"approved={len(result.approved_thread_ids)}, "
                f"in_revision={len(result.in_revision_thread_ids)}, "
                f"killed={len(result.killed_thread_ids)}"
            ),
        )
        return result
    except Exception:
        store.complete_session(persisted_sid, status="failed", summary="v3 IC cycle failed")
        raise


__all__ = [
    "ICCycleResult",
    "InvestmentCommitteeEngine",
    "OriginatedThreadResult",
    "OriginationResult",
    "RedTeamRoundResult",
    "run_ic_pass",
]
