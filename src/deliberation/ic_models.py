"""Trading Council v3 IC Memo Schemas, Prompt Builders & Consensus State Machine.

Pure-Python domain module (zero ``neuros`` imports, zero I/O or store dependency)
defining structured Investment Committee (IC) memos, adversarial red-team replies,
anti-spoofing JSON parsers, prompt builders, and the deterministic multi-round
consensus state machine.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Mapping, Sequence

from src.deliberation.providers import (
    VALID_VERDICTS,
    Verdict,
    clamp_confidence,
    extract_json_payload,
    normalize_verdict,
)
from src.desks.registry import DeskSpec

VALID_MEMO_KINDS: frozenset[str] = frozenset({"trade_pick", "strategy"})
VALID_TRADE_ACTIONS: frozenset[str] = frozenset(
    {
        "buy",
        "sell",
        "buy_to_open",
        "sell_to_open",
        "buy_to_close",
        "sell_to_close",
    }
)
VALID_ROUND_STATUSES: frozenset[str] = frozenset(
    {"CONSENSUS_APPROVED", "IN_REVISION", "KILLED"}
)

MIN_VERSION_NUM: int = 1
MAX_VERSION_NUM: int = 10
DEFAULT_MAX_ROUNDS: int = 8
MAX_ROUNDS_ENV_VAR: str = "TRADING_COUNCIL_MAX_ROUNDS"

MemoKind = Literal["trade_pick", "strategy"]
RoundStatus = Literal["CONSENSUS_APPROVED", "IN_REVISION", "KILLED"]


def resolve_max_rounds(
    max_rounds: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve and validate the IC deliberation round cap.

    - When ``max_rounds`` is explicitly provided (not ``None``), strictly
      validates that it is a non-bool integer in
      ``MIN_VERSION_NUM..MAX_VERSION_NUM`` (``1..10``), raising ``ValueError``
      otherwise.
    - When ``max_rounds`` is ``None``, reads ``TRADING_COUNCIL_MAX_ROUNDS``
      from ``env`` (default ``os.environ``). If unset, blank, or non-integer,
      returns ``DEFAULT_MAX_ROUNDS`` (``8``). Otherwise clamps the parsed
      integer to ``MIN_VERSION_NUM..MAX_VERSION_NUM`` (``1..10``).
    """
    if max_rounds is not None:
        return _require_int_in_range(
            max_rounds,
            "max_rounds",
            min_value=MIN_VERSION_NUM,
            max_value=MAX_VERSION_NUM,
        )

    source_env = os.environ if env is None else env
    raw = source_env.get(MAX_ROUNDS_ENV_VAR)
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_MAX_ROUNDS
    try:
        parsed = int(raw.strip())
    except ValueError:
        return DEFAULT_MAX_ROUNDS
    return max(MIN_VERSION_NUM, min(MAX_VERSION_NUM, parsed))


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _normalize_desk_id(desk_id: Any, field_name: str = "desk_id") -> str:
    raw = _require_non_empty_str(desk_id, field_name).lower().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", raw):
        raise ValueError(
            f"{field_name} must match ^[a-z][a-z0-9_]*$, got {desk_id!r}"
        )
    return raw


def _require_int_in_range(
    value: Any,
    field_name: str,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {value!r}")
    if value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}, got {value}")
    return value


def _require_finite_float(
    value: Any,
    field_name: str,
    *,
    allow_zero: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    if allow_zero:
        if result < 0.0:
            raise ValueError(f"{field_name} must be >= 0, got {result}")
    else:
        if result <= 0.0:
            raise ValueError(f"{field_name} must be > 0, got {result}")
    return result


def _validate_non_empty_value(value: Any, field_name: str) -> Any:
    if isinstance(value, str):
        return _require_non_empty_str(value, field_name)
    if isinstance(value, list):
        if not value:
            raise ValueError(f"{field_name} must not be empty")
        return list(value)
    if isinstance(value, Mapping):
        if not value:
            raise ValueError(f"{field_name} must not be empty")
        return dict(value)
    raise ValueError(
        f"{field_name} must be a non-empty string, list, or dict, got {type(value).__name__}"
    )


def _validate_evidence(evidence: Any) -> list[Any] | dict[str, Any]:
    if isinstance(evidence, list):
        if not evidence:
            raise ValueError("evidence must be a non-empty list or dict")
        return list(evidence)
    if isinstance(evidence, Mapping):
        if not evidence:
            raise ValueError("evidence must be a non-empty list or dict")
        return dict(evidence)
    raise ValueError(
        f"evidence must be a non-empty list or dict, got {type(evidence).__name__}"
    )


def _validate_citations(
    citations: Any,
    field_name: str = "citations",
    *,
    allow_empty: bool = True,
) -> list[dict[str, Any]]:
    if citations is None:
        if allow_empty:
            return []
        raise ValueError(f"{field_name} must contain at least one citation")
    if isinstance(citations, (str, bytes)) or not isinstance(citations, Sequence):
        raise ValueError(f"{field_name} must be a list of citation dicts")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(citations):
        if not isinstance(item, Mapping) or not item:
            raise ValueError(
                f"{field_name}[{idx}] must be a non-empty mapping, got {item!r}"
            )
        entry: dict[str, Any] = {}
        for key, val in item.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    f"{field_name}[{idx}] keys must be non-empty strings, got {key!r}"
                )
            entry[key.strip()] = val
        normalized.append(entry)
    if not allow_empty and not normalized:
        raise ValueError(f"{field_name} must contain at least one citation")
    return normalized


def _validate_gaps(gaps: Any, field_name: str = "gaps") -> list[str]:
    if gaps is None:
        return []
    if isinstance(gaps, (str, bytes)) or not isinstance(gaps, Sequence):
        raise ValueError(f"{field_name} must be a list of non-empty strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(gaps):
        text = _require_non_empty_str(item, f"{field_name}[{idx}]")
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


def _validate_trade_params(
    memo_kind: MemoKind,
    trade_params: Any,
) -> dict[str, Any]:
    if not isinstance(trade_params, Mapping):
        raise ValueError(
            f"trade_params must be a mapping, got {type(trade_params).__name__}"
        )
    params = dict(trade_params)

    if memo_kind == "trade_pick":
        required_keys = (
            "action",
            "asset_type",
            "entry_price",
            "stop_price",
            "target_price",
        )
        missing = [k for k in required_keys if k not in params]
        if missing:
            raise ValueError(
                f"trade_pick trade_params missing required fields: {', '.join(missing)}"
            )
        has_quantity = "quantity" in params and params["quantity"] is not None
        has_risk_usd = "risk_usd" in params and params["risk_usd"] is not None
        if not has_quantity and not has_risk_usd:
            raise ValueError(
                "trade_pick trade_params requires at least one of 'quantity' or 'risk_usd'"
            )

        action = _require_non_empty_str(params["action"], "trade_params.action").lower().replace("-", "_")
        if action not in VALID_TRADE_ACTIONS:
            raise ValueError(
                f"trade_params.action must be one of {sorted(VALID_TRADE_ACTIONS)}, got {params['action']!r}"
            )
        params["action"] = action
        params["asset_type"] = (
            _require_non_empty_str(params["asset_type"], "trade_params.asset_type")
            .lower()
            .replace("-", "_")
        )
        params["entry_price"] = _require_finite_float(
            params["entry_price"], "trade_params.entry_price", allow_zero=False
        )
        params["stop_price"] = _require_finite_float(
            params["stop_price"], "trade_params.stop_price", allow_zero=True
        )
        params["target_price"] = _require_finite_float(
            params["target_price"], "trade_params.target_price", allow_zero=False
        )
        if has_quantity:
            params["quantity"] = _require_finite_float(
                params["quantity"], "trade_params.quantity", allow_zero=False
            )
        if has_risk_usd:
            params["risk_usd"] = _require_finite_float(
                params["risk_usd"], "trade_params.risk_usd", allow_zero=True
            )
        return params

    # memo_kind == "strategy"
    required_keys = (
        "rules",
        "universe",
        "entry_signal",
        "exit_signal",
        "risk_budget_usd",
    )
    missing = [k for k in required_keys if k not in params]
    if missing:
        raise ValueError(
            f"strategy trade_params missing required fields: {', '.join(missing)}"
        )
    params["rules"] = _validate_non_empty_value(params["rules"], "trade_params.rules")
    params["universe"] = _validate_non_empty_value(
        params["universe"], "trade_params.universe"
    )
    params["entry_signal"] = _validate_non_empty_value(
        params["entry_signal"], "trade_params.entry_signal"
    )
    params["exit_signal"] = _validate_non_empty_value(
        params["exit_signal"], "trade_params.exit_signal"
    )
    params["risk_budget_usd"] = _require_finite_float(
        params["risk_budget_usd"], "trade_params.risk_budget_usd", allow_zero=False
    )
    return params


@dataclass(frozen=True)
class InvestmentMemo:
    """Structured Investment Committee memo (v1..v10) for a trade pick or strategy."""

    memo_kind: MemoKind
    version_num: int
    desk_id: str
    title: str
    symbol: str | None
    thesis: str
    evidence: list[Any] | dict[str, Any]
    trade_params: dict[str, Any]
    bear_case: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    changes_summary: str | None = None

    def __post_init__(self) -> None:
        raw_kind = _require_non_empty_str(self.memo_kind, "memo_kind").lower().replace("-", "_")
        if raw_kind not in VALID_MEMO_KINDS:
            raise ValueError(
                f"memo_kind must be one of {sorted(VALID_MEMO_KINDS)}, got {self.memo_kind!r}"
            )
        memo_kind: MemoKind = raw_kind  # type: ignore[assignment]
        object.__setattr__(self, "memo_kind", memo_kind)

        version_num = _require_int_in_range(
            self.version_num,
            "version_num",
            min_value=MIN_VERSION_NUM,
            max_value=MAX_VERSION_NUM,
        )
        object.__setattr__(self, "version_num", version_num)

        object.__setattr__(self, "desk_id", _normalize_desk_id(self.desk_id))
        object.__setattr__(self, "title", _require_non_empty_str(self.title, "title"))

        if memo_kind == "trade_pick":
            symbol: str | None = _require_non_empty_str(self.symbol, "symbol").upper()
        else:
            if self.symbol is None:
                symbol = None
            elif isinstance(self.symbol, str):
                stripped = self.symbol.strip().upper()
                symbol = stripped if stripped else None
            else:
                raise ValueError(
                    f"symbol must be a string or None for strategy memos, got {self.symbol!r}"
                )
        object.__setattr__(self, "symbol", symbol)

        object.__setattr__(self, "thesis", _require_non_empty_str(self.thesis, "thesis"))
        object.__setattr__(self, "evidence", _validate_evidence(self.evidence))
        object.__setattr__(
            self,
            "trade_params",
            _validate_trade_params(memo_kind, self.trade_params),
        )
        object.__setattr__(
            self, "bear_case", _require_non_empty_str(self.bear_case, "bear_case")
        )
        object.__setattr__(
            self,
            "citations",
            _validate_citations(self.citations, "citations", allow_empty=True),
        )

        if version_num >= 2:
            changes = _require_non_empty_str(
                self.changes_summary, "changes_summary"
            )
        else:
            if self.changes_summary is None:
                changes = None
            elif isinstance(self.changes_summary, str):
                stripped_changes = self.changes_summary.strip()
                changes = stripped_changes if stripped_changes else None
            else:
                raise ValueError(
                    f"changes_summary must be a string or None, got {self.changes_summary!r}"
                )
        object.__setattr__(self, "changes_summary", changes)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        default_desk_id: str | None = None,
        enforce_desk_id: bool = False,
        reject_spoofed_desk_id: bool = False,
        default_version_num: int | None = None,
        enforce_version_num: bool = False,
    ) -> InvestmentMemo:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"InvestmentMemo payload must be a mapping, got {type(data).__name__}"
            )

        if enforce_desk_id:
            if default_desk_id is None:
                raise ValueError(
                    "default_desk_id is required when enforce_desk_id=True"
                )
            expected_desk = _normalize_desk_id(default_desk_id)
            if reject_spoofed_desk_id and data.get("desk_id") is not None:
                claimed_desk = _normalize_desk_id(data["desk_id"])
                if claimed_desk != expected_desk:
                    raise ValueError(
                        f"Spoofed desk_id rejected: expected {expected_desk!r}, got {claimed_desk!r}"
                    )
            resolved_desk_id: Any = expected_desk
        else:
            resolved_desk_id = data.get("desk_id") or default_desk_id

        if enforce_version_num:
            if default_version_num is None:
                raise ValueError(
                    "default_version_num is required when enforce_version_num=True"
                )
            resolved_version: Any = default_version_num
        else:
            resolved_version = (
                data["version_num"]
                if "version_num" in data and data["version_num"] is not None
                else default_version_num
            )

        required_keys = (
            "memo_kind",
            "title",
            "thesis",
            "evidence",
            "trade_params",
            "bear_case",
        )
        missing = [k for k in required_keys if k not in data]
        if resolved_version is None:
            missing.append("version_num")
        if missing:
            raise ValueError(
                f"InvestmentMemo missing required fields: {', '.join(missing)}"
            )

        return cls(
            memo_kind=data["memo_kind"],
            version_num=resolved_version,
            desk_id=resolved_desk_id,
            title=data["title"],
            symbol=data.get("symbol"),
            thesis=data["thesis"],
            evidence=data["evidence"],
            trade_params=data["trade_params"],
            bear_case=data["bear_case"],
            citations=data.get("citations", []),
            changes_summary=data.get("changes_summary"),
        )


@dataclass(frozen=True)
class RedTeamReply:
    """Structured peer red-team critique and verdict on an InvestmentMemo."""

    desk_id: str
    verdict: Verdict
    confidence: float
    rationale: str
    gaps: list[str] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "desk_id", _normalize_desk_id(self.desk_id))
        verdict = normalize_verdict(self.verdict)
        object.__setattr__(self, "verdict", verdict)

        if isinstance(self.confidence, bool) or not isinstance(
            self.confidence, (int, float)
        ):
            raise ValueError(
                f"confidence must be a finite number in [0.0, 1.0], got {self.confidence!r}"
            )
        conf = float(self.confidence)
        if not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
            raise ValueError(
                f"confidence must be in [0.0, 1.0], got {self.confidence!r}"
            )
        object.__setattr__(self, "confidence", conf)

        object.__setattr__(
            self, "rationale", _require_non_empty_str(self.rationale, "rationale")
        )
        gaps = _validate_gaps(self.gaps, "gaps")
        if verdict == "REVISE" and not gaps:
            raise ValueError(
                "REVISE red-team reply must include at least one explicit gap/question in 'gaps'"
            )
        object.__setattr__(self, "gaps", gaps)
        object.__setattr__(
            self,
            "citations",
            _validate_citations(self.citations, "citations", allow_empty=True),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        default_desk_id: str | None = None,
        enforce_desk_id: bool = False,
        reject_spoofed_desk_id: bool = False,
        clamp_out_of_range_confidence: bool = False,
    ) -> RedTeamReply:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"RedTeamReply payload must be a mapping, got {type(data).__name__}"
            )

        if enforce_desk_id:
            if default_desk_id is None:
                raise ValueError(
                    "default_desk_id is required when enforce_desk_id=True"
                )
            expected_desk = _normalize_desk_id(default_desk_id)
            if reject_spoofed_desk_id and data.get("desk_id") is not None:
                claimed_desk = _normalize_desk_id(data["desk_id"])
                if claimed_desk != expected_desk:
                    raise ValueError(
                        f"Spoofed desk_id rejected: expected {expected_desk!r}, got {claimed_desk!r}"
                    )
            resolved_desk_id: Any = expected_desk
        else:
            resolved_desk_id = data.get("desk_id") or default_desk_id

        required_keys = ("verdict", "confidence", "rationale")
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise ValueError(
                f"RedTeamReply missing required fields: {', '.join(missing)}"
            )

        raw_conf = data["confidence"]
        confidence = (
            clamp_confidence(raw_conf) if clamp_out_of_range_confidence else raw_conf
        )
        return cls(
            desk_id=resolved_desk_id,
            verdict=normalize_verdict(data["verdict"]),
            confidence=confidence,
            rationale=data["rationale"],
            gaps=data.get("gaps", []),
            citations=data.get("citations", []),
        )


@dataclass(frozen=True)
class RoundEvaluation:
    """Deterministic outcome of evaluating one IC red-team round."""

    next_status: RoundStatus
    approvals: int
    revises: int
    rejects: int
    eligible_voters: int
    required_approvals: int
    open_gaps: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        status = _require_non_empty_str(self.next_status, "next_status").upper()
        if status not in VALID_ROUND_STATUSES:
            raise ValueError(
                f"next_status must be one of {sorted(VALID_ROUND_STATUSES)}, got {self.next_status!r}"
            )
        object.__setattr__(self, "next_status", status)
        object.__setattr__(
            self, "approvals", _require_int_in_range(self.approvals, "approvals", min_value=0)
        )
        object.__setattr__(
            self, "revises", _require_int_in_range(self.revises, "revises", min_value=0)
        )
        object.__setattr__(
            self, "rejects", _require_int_in_range(self.rejects, "rejects", min_value=0)
        )
        object.__setattr__(
            self,
            "eligible_voters",
            _require_int_in_range(self.eligible_voters, "eligible_voters", min_value=0),
        )
        object.__setattr__(
            self,
            "required_approvals",
            _require_int_in_range(
                self.required_approvals, "required_approvals", min_value=0
            ),
        )
        object.__setattr__(self, "open_gaps", _validate_gaps(self.open_gaps, "open_gaps"))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_investment_memo(
    raw_text: str,
    *,
    desk_id: str,
    version_num: int = 1,
    reject_spoofed_desk_id: bool = False,
) -> InvestmentMemo:
    """Extract and strictly validate an InvestmentMemo with anti-spoofing desk enforcement."""
    normalized_desk = _normalize_desk_id(desk_id)
    validated_version = _require_int_in_range(
        version_num,
        "version_num",
        min_value=MIN_VERSION_NUM,
        max_value=MAX_VERSION_NUM,
    )
    payload = extract_json_payload(raw_text)
    if not isinstance(payload, dict):
        raise ValueError(
            f"Expected JSON object for InvestmentMemo, got {type(payload).__name__}"
        )
    if "memo" in payload and isinstance(payload["memo"], dict) and "memo_kind" not in payload:
        payload = payload["memo"]
    return InvestmentMemo.from_dict(
        payload,
        default_desk_id=normalized_desk,
        enforce_desk_id=True,
        reject_spoofed_desk_id=reject_spoofed_desk_id,
        default_version_num=validated_version,
        enforce_version_num=True,
    )


def parse_red_team_reply(
    raw_text: str,
    *,
    desk_id: str,
    reject_spoofed_desk_id: bool = False,
) -> RedTeamReply:
    """Extract and strictly validate a RedTeamReply with anti-spoofing desk enforcement."""
    normalized_desk = _normalize_desk_id(desk_id)
    payload = extract_json_payload(raw_text)
    if not isinstance(payload, dict):
        raise ValueError(
            f"Expected JSON object for RedTeamReply, got {type(payload).__name__}"
        )
    if "reply" in payload and isinstance(payload["reply"], dict) and "verdict" not in payload:
        payload = payload["reply"]
    return RedTeamReply.from_dict(
        payload,
        default_desk_id=normalized_desk,
        enforce_desk_id=True,
        reject_spoofed_desk_id=reject_spoofed_desk_id,
        clamp_out_of_range_confidence=False,
    )


def required_ic_approvals(eligible_voters: int) -> int:
    """Return minimum peer approvals required for >= 2/3 IC consensus."""
    count = _require_int_in_range(eligible_voters, "eligible_voters", min_value=0)
    if count == 0:
        return 0
    return (count * 2 + 2) // 3


def evaluate_round_consensus(
    replies: Sequence[RedTeamReply],
    *,
    originating_desk: str,
    round_num: int = 1,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    eligible_desks: Sequence[str] | None = None,
) -> RoundEvaluation:
    """Evaluate a round of peer RedTeamReplies into the next IC memo state.

    Rules:
    - Filters out self-votes (``reply.desk_id == originating_desk``) and
      deduplicates per desk (keeping the latest reply per desk).
    - If ``eligible_desks`` is provided, only replies from non-originating
      eligible desks are counted and ``eligible_voters`` is the size of that
      peer panel; otherwise ``eligible_voters`` is the number of unique peer
      voters present in ``replies``.
    - ``>= 2/3`` ``APPROVE`` -> ``CONSENSUS_APPROVED``.
    - Strict ``REJECT`` majority (``rejects > eligible_voters / 2``) or
      ``round_num >= max_rounds`` without consensus -> ``KILLED``.
    - Otherwise, if at least one ``REVISE`` reply exists and
      ``round_num < max_rounds`` -> ``IN_REVISION`` with aggregated ``open_gaps``.
    - If consensus is not reached and no ``REVISE`` replies exist (or zero
      eligible peer voters) -> ``KILLED``.
    """
    norm_originating = _normalize_desk_id(originating_desk, "originating_desk")
    validated_round = _require_int_in_range(round_num, "round_num", min_value=1)
    validated_max_rounds = _require_int_in_range(max_rounds, "max_rounds", min_value=1)

    allowed_peers: set[str] | None = None
    if eligible_desks is not None:
        if isinstance(eligible_desks, (str, bytes)) or not isinstance(
            eligible_desks, Sequence
        ):
            raise ValueError("eligible_desks must be a sequence of desk IDs")
        allowed_peers = {
            _normalize_desk_id(d, "eligible_desks item") for d in eligible_desks
        }
        allowed_peers.discard(norm_originating)

    deduped: dict[str, RedTeamReply] = {}
    for reply in replies:
        if not isinstance(reply, RedTeamReply):
            raise TypeError(
                f"replies must contain RedTeamReply instances, got {type(reply).__name__}"
            )
        if reply.desk_id == norm_originating:
            continue
        if allowed_peers is not None and reply.desk_id not in allowed_peers:
            continue
        deduped[reply.desk_id] = reply

    eligible_voters = (
        len(allowed_peers) if allowed_peers is not None else len(deduped)
    )
    required_approvals = required_ic_approvals(eligible_voters)

    approvals = 0
    revises = 0
    rejects = 0
    aggregated_gaps: list[str] = []
    seen_gaps: set[str] = set()

    for reply in deduped.values():
        if reply.verdict == "APPROVE":
            approvals += 1
        elif reply.verdict == "REVISE":
            revises += 1
            for gap in reply.gaps:
                if gap not in seen_gaps:
                    seen_gaps.add(gap)
                    aggregated_gaps.append(gap)
        elif reply.verdict == "REJECT":
            rejects += 1

    if eligible_voters == 0:
        return RoundEvaluation(
            next_status="KILLED",
            approvals=0,
            revises=0,
            rejects=0,
            eligible_voters=0,
            required_approvals=0,
            open_gaps=[],
        )

    if approvals >= required_approvals:
        return RoundEvaluation(
            next_status="CONSENSUS_APPROVED",
            approvals=approvals,
            revises=revises,
            rejects=rejects,
            eligible_voters=eligible_voters,
            required_approvals=required_approvals,
            open_gaps=[],
        )

    has_reject_majority = rejects * 2 > eligible_voters
    if has_reject_majority or validated_round >= validated_max_rounds or revises == 0:
        return RoundEvaluation(
            next_status="KILLED",
            approvals=approvals,
            revises=revises,
            rejects=rejects,
            eligible_voters=eligible_voters,
            required_approvals=required_approvals,
            open_gaps=aggregated_gaps,
        )

    return RoundEvaluation(
        next_status="IN_REVISION",
        approvals=approvals,
        revises=revises,
        rejects=rejects,
        eligible_voters=eligible_voters,
        required_approvals=required_approvals,
        open_gaps=aggregated_gaps,
    )


def _extract_desk_fields(desk_spec: DeskSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(desk_spec, DeskSpec):
        return {
            "desk_id": desk_spec.desk_id,
            "display_name": desk_spec.display_name,
            "mandate": desk_spec.mandate,
            "research_focus": list(desk_spec.research_focus),
            "system_prompt": desk_spec.system_prompt,
        }
    if isinstance(desk_spec, Mapping):
        desk_id = _normalize_desk_id(desk_spec.get("desk_id"))
        display_name = _require_non_empty_str(
            desk_spec.get("display_name", desk_id), "desk_spec.display_name"
        )
        mandate = _require_non_empty_str(
            desk_spec.get("mandate", "Investment committee research desk"),
            "desk_spec.mandate",
        )
        raw_focus = desk_spec.get("research_focus", ())
        focus = list(raw_focus) if isinstance(raw_focus, Sequence) and not isinstance(raw_focus, (str, bytes)) else []
        system_prompt = _require_non_empty_str(
            desk_spec.get("system_prompt", mandate), "desk_spec.system_prompt"
        )
        return {
            "desk_id": desk_id,
            "display_name": display_name,
            "mandate": mandate,
            "research_focus": focus,
            "system_prompt": system_prompt,
        }
    raise TypeError(
        f"desk_spec must be a DeskSpec or mapping, got {type(desk_spec).__name__}"
    )


def _serialize_context_block(payload: Any) -> str:
    if payload is None:
        return "null"
    if isinstance(payload, str):
        return payload.strip() or "(none)"
    return json.dumps(payload, indent=2, sort_keys=True, default=str)


def build_origination_prompt(
    desk_spec: DeskSpec | Mapping[str, Any],
    portfolio_snapshot: Mapping[str, Any],
    ic_memory: Any,
    research_packet: Any,
) -> str:
    """Build the IC Memo v1 origination prompt for a research desk."""
    desk = _extract_desk_fields(desk_spec)
    focus_lines = "\n".join(f"- {item}" for item in desk["research_focus"])
    focus_section = f"\nResearch Focus:\n{focus_lines}\n" if focus_lines else ""

    snapshot_block = _serialize_context_block(dict(portfolio_snapshot))
    memory_block = _serialize_context_block(ic_memory)
    research_block = _serialize_context_block(research_packet)

    return (
        f"{desk['system_prompt']}\n\n"
        f"Role: `{desk['desk_id']}` ({desk['display_name']}) — IC Memo Origination (v1).\n"
        f"Mandate: {desk['mandate']}\n"
        f"{focus_section}\n"
        "Trading Council Hard Limits (COUNCIL.md — strictly non-negotiable):\n"
        "- Never propose GOOGL or GOOG (shares or options).\n"
        "- Defined risk only: explicit entry_price, stop_price, target_price, and quantity or risk_usd.\n"
        "- Options must satisfy OI >= 100, bid-ask spread < 10%, >= 21 DTE on long options, and no naked shorts.\n"
        "- Ground every key claim in verifiable citations from the research packet and include an honest bear_case.\n\n"
        "Portfolio Snapshot:\n"
        f"```json\n{snapshot_block}\n```\n\n"
        "IC Memory (Prior Decisions, Lessons & Open Context):\n"
        f"```json\n{memory_block}\n```\n\n"
        "Research Packet:\n"
        f"```json\n{research_block}\n```\n\n"
        "Respond ONLY with a single valid JSON object (no extra prose) matching ONE of the two memo kinds below.\n"
        "For a `trade_pick` memo (`symbol` required; `trade_params` requires action, asset_type, entry_price, stop_price, target_price, and quantity and/or risk_usd):\n"
        "{\n"
        '  "memo_kind": "trade_pick",\n'
        '  "version_num": 1,\n'
        f'  "desk_id": "{desk["desk_id"]}",\n'
        '  "title": "Concise thesis title",\n'
        '  "symbol": "NVDA",\n'
        '  "thesis": "Core catalyst, edge, and risk/reward thesis",\n'
        '  "evidence": ["Quantified data point 1", "Quantified data point 2"],\n'
        '  "trade_params": {\n'
        '    "action": "buy",\n'
        '    "asset_type": "stock",\n'
        '    "entry_price": 125.0,\n'
        '    "stop_price": 118.0,\n'
        '    "target_price": 142.0,\n'
        '    "quantity": 10,\n'
        '    "risk_usd": 70.0\n'
        "  },\n"
        '  "bear_case": "Key invalidation scenario and downside risks",\n'
        '  "citations": [{"source": "source_name", "ref": "url_or_filing_id", "claim": "cited fact"}]\n'
        "}\n\n"
        "Or for a `strategy` memo (`symbol` optional; `trade_params` requires rules, universe, entry_signal, exit_signal, risk_budget_usd):\n"
        "{\n"
        '  "memo_kind": "strategy",\n'
        '  "version_num": 1,\n'
        f'  "desk_id": "{desk["desk_id"]}",\n'
        '  "title": "Repeatable strategy title",\n'
        '  "symbol": null,\n'
        '  "thesis": "Structural edge and regime hypothesis",\n'
        '  "evidence": ["Backtest or empirical support"],\n'
        '  "trade_params": {\n'
        '    "rules": ["Rule 1", "Rule 2"],\n'
        '    "universe": ["Liquid large-cap equities"],\n'
        '    "entry_signal": "Explicit entry trigger",\n'
        '    "exit_signal": "Explicit stop/target/time exit",\n'
        '    "risk_budget_usd": 150.0\n'
        "  },\n"
        '  "bear_case": "Regime where strategy underperforms and drawdown risks",\n'
        '  "citations": [{"source": "source_name", "ref": "url_or_id", "claim": "cited fact"}]\n'
        "}\n"
    )


def build_red_team_prompt(
    desk_spec: DeskSpec | Mapping[str, Any],
    memo: InvestmentMemo | Mapping[str, Any],
    counter_research_packet: Any,
) -> str:
    """Build the adversarial peer red-team prompt for reviewing an InvestmentMemo."""
    desk = _extract_desk_fields(desk_spec)
    memo_dict = memo.to_dict() if isinstance(memo, InvestmentMemo) else dict(memo)
    memo_block = _serialize_context_block(memo_dict)
    counter_block = _serialize_context_block(counter_research_packet)

    return (
        f"{desk['system_prompt']}\n\n"
        f"Role: `{desk['desk_id']}` ({desk['display_name']}) — Adversarial Red-Team Review.\n"
        f"Mandate: {desk['mandate']}\n\n"
        "Review Instructions:\n"
        "- Do NOT rubber-stamp. Independently challenge the memo's thesis, evidence, citations, bear_case, sizing, and COUNCIL.md compliance.\n"
        "- Issue a verdict of `APPROVE`, `REVISE`, or `REJECT` with `confidence` in [0.0, 1.0].\n"
        "- If you vote `REVISE`, you MUST populate `gaps` with explicit, actionable questions or evidence gaps the originating desk must resolve.\n"
        "- Cite independent counter-evidence from the Counter-Research Packet in `citations`.\n\n"
        "Investment Memo Under Review:\n"
        f"```json\n{memo_block}\n```\n\n"
        "Independent Counter-Research Packet:\n"
        f"```json\n{counter_block}\n```\n\n"
        "Respond ONLY with a single valid JSON object (no extra prose) matching this schema:\n"
        "{\n"
        f'  "desk_id": "{desk["desk_id"]}",\n'
        '  "verdict": "APPROVE | REVISE | REJECT",\n'
        '  "confidence": 0.75,\n'
        '  "rationale": "Specific adversarial assessment and justification for your verdict",\n'
        '  "gaps": ["Explicit gap or question to resolve (required if verdict is REVISE)"],\n'
        '  "citations": [{"source": "counter_source", "ref": "url_or_id", "claim": "counter-evidence"}]\n'
        "}\n"
    )


def build_revision_prompt(
    desk_spec: DeskSpec | Mapping[str, Any],
    prior_memo: InvestmentMemo | Mapping[str, Any],
    revise_replies: Sequence[RedTeamReply | Mapping[str, Any]],
    followup_research_packet: Any,
) -> str:
    """Build the IC Memo v2..v10 revision prompt incorporating peer gaps and follow-up research."""
    desk = _extract_desk_fields(desk_spec)
    prior_dict = (
        prior_memo.to_dict() if isinstance(prior_memo, InvestmentMemo) else dict(prior_memo)
    )
    prior_version = _require_int_in_range(
        prior_dict.get("version_num", 1),
        "version_num",
        min_value=MIN_VERSION_NUM,
        max_value=MAX_VERSION_NUM - 1,
    )
    next_version = prior_version + 1

    normalized_replies: list[dict[str, Any]] = []
    open_gaps: list[str] = []
    seen_gaps: set[str] = set()
    for reply in revise_replies:
        entry = reply.to_dict() if isinstance(reply, RedTeamReply) else dict(reply)
        normalized_replies.append(entry)
        for gap in entry.get("gaps", ()) or ():
            if isinstance(gap, str) and gap.strip() and gap.strip() not in seen_gaps:
                seen_gaps.add(gap.strip())
                open_gaps.append(gap.strip())

    gaps_checklist = (
        "\n".join(f"- {gap}" for gap in open_gaps)
        if open_gaps
        else "- Address all peer red-team critiques below."
    )
    prior_block = _serialize_context_block(prior_dict)
    replies_block = _serialize_context_block(normalized_replies)
    followup_block = _serialize_context_block(followup_research_packet)

    return (
        f"{desk['system_prompt']}\n\n"
        f"Role: `{desk['desk_id']}` ({desk['display_name']}) — IC Memo Revision (v{next_version}).\n"
        f"Mandate: {desk['mandate']}\n\n"
        "Revision Instructions:\n"
        "- Directly resolve every open gap raised by peer red-team desks using the Follow-Up Research Packet.\n"
        "- Tighten trade_params, evidence, bear_case, and citations as needed; preserve COUNCIL.md hard limits.\n"
        f"- Set `version_num` to {next_version} and provide a non-empty `changes_summary` detailing how each gap was addressed.\n\n"
        "Open Gaps To Resolve:\n"
        f"{gaps_checklist}\n\n"
        f"Prior Memo (v{prior_version}):\n"
        f"```json\n{prior_block}\n```\n\n"
        "Peer REVISE Replies & Counter-Citations:\n"
        f"```json\n{replies_block}\n```\n\n"
        "Follow-Up Research Packet:\n"
        f"```json\n{followup_block}\n```\n\n"
        "Respond ONLY with a single valid JSON object (no extra prose) matching the InvestmentMemo schema:\n"
        "{\n"
        f'  "memo_kind": "{prior_dict.get("memo_kind", "trade_pick")}",\n'
        f'  "version_num": {next_version},\n'
        f'  "desk_id": "{desk["desk_id"]}",\n'
        '  "title": "Updated thesis title",\n'
        '  "symbol": "SYMBOL_OR_NULL",\n'
        '  "thesis": "Revised thesis addressing peer critiques",\n'
        '  "evidence": ["Updated quantified evidence"],\n'
        '  "trade_params": {},\n'
        '  "bear_case": "Updated bear case incorporating red-team risks",\n'
        '  "citations": [{"source": "source_name", "ref": "url_or_id", "claim": "cited fact"}],\n'
        '  "changes_summary": "Concise point-by-point summary of revisions addressing all open gaps"\n'
        "}\n"
    )


__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "InvestmentMemo",
    "MAX_VERSION_NUM",
    "MIN_VERSION_NUM",
    "MemoKind",
    "RedTeamReply",
    "RoundEvaluation",
    "RoundStatus",
    "VALID_MEMO_KINDS",
    "VALID_ROUND_STATUSES",
    "VALID_TRADE_ACTIONS",
    "VALID_VERDICTS",
    "Verdict",
    "build_origination_prompt",
    "build_red_team_prompt",
    "build_revision_prompt",
    "evaluate_round_consensus",
    "parse_investment_memo",
    "parse_red_team_reply",
    "required_ic_approvals",
    "resolve_max_rounds",
]
