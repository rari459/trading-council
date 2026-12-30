"""3-agent CLI deliberation provider runner and structured schemas.

Pure-Python domain module (zero ``neuros`` imports) supporting Gemini, Codex,
and Claude CLI providers for Round 1 (Pitch) and Round 2 (Cross-Critique & Vote).
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

from src.policy import InstrumentType, Sleeve

SUPPORTED_PROVIDERS: tuple[str, ...] = ("gemini", "codex", "claude")
VALID_SIDES: frozenset[str] = frozenset({"buy", "sell"})
VALID_SLEEVES: frozenset[str] = frozenset(s.value for s in Sleeve)
VALID_INSTRUMENTS: frozenset[str] = frozenset(i.value for i in InstrumentType)
VALID_VERDICTS: frozenset[str] = frozenset({"APPROVE", "REVISE", "REJECT"})

Verdict = Literal["APPROVE", "REVISE", "REJECT"]

CommandExecutor = Callable[
    [Sequence[str], str | None, float],
    subprocess.CompletedProcess[str],
]

_FENCED_BLOCK_RE = re.compile(
    r"```(?P<lang>[a-zA-Z0-9_-]*)\s*\n(?P<body>.*?)```",
    re.DOTALL,
)


class JSONExtractionError(ValueError):
    """Raised when no valid JSON object or array can be extracted from output."""


def _normalize_agent_name(agent_name: str) -> str:
    if not isinstance(agent_name, str) or not agent_name.strip():
        raise ValueError("agent_name must be a non-empty string")
    return agent_name.strip().lower()


def _require_finite_float(value: Any, field_name: str, *, allow_zero: bool = True) -> float:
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


def _optional_finite_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _require_finite_float(value, field_name, allow_zero=True)


def _optional_non_negative_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def normalize_verdict(raw_verdict: Any) -> Verdict:
    """Normalize a raw verdict string to APPROVE, REVISE, or REJECT."""
    if not isinstance(raw_verdict, str) or not raw_verdict.strip():
        raise ValueError(f"verdict must be a non-empty string, got {raw_verdict!r}")
    cleaned = raw_verdict.strip().upper()
    if cleaned not in VALID_VERDICTS:
        raise ValueError(
            f"verdict must be one of {sorted(VALID_VERDICTS)}, got {raw_verdict!r}"
        )
    return cleaned  # type: ignore[return-value]


def clamp_confidence(raw_confidence: Any) -> float:
    """Validate numeric confidence and clamp into [0.0, 1.0]."""
    if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, (int, float)):
        raise ValueError(
            f"confidence must be a finite number, got {raw_confidence!r}"
        )
    value = float(raw_confidence)
    if not math.isfinite(value):
        raise ValueError(
            f"confidence must be a finite number, got {raw_confidence!r}"
        )
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


@dataclass(frozen=True)
class TradeProposal:
    """Structured Round 1 trade proposal emitted by a council agent."""

    agent_name: str
    ticker: str
    side: str
    sleeve: str
    instrument: str
    thesis: str
    entry_price: float
    stop_price: float
    target_price: float
    notional_usd: float
    risk_usd: float
    horizon: str
    dte: int | None = None
    open_interest: int | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    is_closing: bool = False
    is_covered: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_name", _normalize_agent_name(self.agent_name))
        ticker = _require_non_empty_str(self.ticker, "ticker").upper()
        object.__setattr__(self, "ticker", ticker)

        side = _require_non_empty_str(self.side, "side").lower()
        if side not in VALID_SIDES:
            raise ValueError(f"side must be one of {sorted(VALID_SIDES)}, got {self.side!r}")
        object.__setattr__(self, "side", side)

        sleeve = _require_non_empty_str(self.sleeve, "sleeve").lower().replace("-", "_")
        if sleeve not in VALID_SLEEVES:
            raise ValueError(
                f"sleeve must be one of {sorted(VALID_SLEEVES)}, got {self.sleeve!r}"
            )
        object.__setattr__(self, "sleeve", sleeve)

        instrument = (
            _require_non_empty_str(self.instrument, "instrument")
            .lower()
            .replace("-", "_")
        )
        if instrument not in VALID_INSTRUMENTS:
            raise ValueError(
                f"instrument must be one of {sorted(VALID_INSTRUMENTS)}, got {self.instrument!r}"
            )
        object.__setattr__(self, "instrument", instrument)

        object.__setattr__(self, "thesis", _require_non_empty_str(self.thesis, "thesis"))
        object.__setattr__(
            self,
            "entry_price",
            _require_finite_float(self.entry_price, "entry_price", allow_zero=False),
        )
        object.__setattr__(
            self,
            "stop_price",
            _require_finite_float(self.stop_price, "stop_price", allow_zero=True),
        )
        object.__setattr__(
            self,
            "target_price",
            _require_finite_float(self.target_price, "target_price", allow_zero=False),
        )
        object.__setattr__(
            self,
            "notional_usd",
            _require_finite_float(self.notional_usd, "notional_usd", allow_zero=True),
        )
        object.__setattr__(
            self,
            "risk_usd",
            _require_finite_float(self.risk_usd, "risk_usd", allow_zero=True),
        )
        object.__setattr__(self, "horizon", _require_non_empty_str(self.horizon, "horizon"))
        object.__setattr__(self, "dte", _optional_non_negative_int(self.dte, "dte"))
        object.__setattr__(
            self,
            "open_interest",
            _optional_non_negative_int(self.open_interest, "open_interest"),
        )
        object.__setattr__(
            self, "bid_price", _optional_finite_float(self.bid_price, "bid_price")
        )
        object.__setattr__(
            self, "ask_price", _optional_finite_float(self.ask_price, "ask_price")
        )
        if not isinstance(self.is_closing, bool):
            raise ValueError(f"is_closing must be a bool, got {self.is_closing!r}")
        if not isinstance(self.is_covered, bool):
            raise ValueError(f"is_covered must be a bool, got {self.is_covered!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        default_agent_name: str | None = None,
        enforce_agent_name: bool = False,
    ) -> TradeProposal:
        if not isinstance(data, Mapping):
            raise ValueError(f"proposal item must be a mapping, got {type(data).__name__}")
        if enforce_agent_name:
            if default_agent_name is None:
                raise ValueError(
                    "default_agent_name is required when enforce_agent_name=True"
                )
            agent_name: Any = default_agent_name
        else:
            agent_name = data.get("agent_name") or default_agent_name
        required_keys = (
            "ticker",
            "side",
            "sleeve",
            "instrument",
            "thesis",
            "entry_price",
            "stop_price",
            "target_price",
            "notional_usd",
            "risk_usd",
            "horizon",
        )
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise ValueError(f"TradeProposal missing required fields: {', '.join(missing)}")
        return cls(
            agent_name=agent_name,  # type: ignore[arg-type]
            ticker=data["ticker"],
            side=data["side"],
            sleeve=data["sleeve"],
            instrument=data["instrument"],
            thesis=data["thesis"],
            entry_price=data["entry_price"],
            stop_price=data["stop_price"],
            target_price=data["target_price"],
            notional_usd=data["notional_usd"],
            risk_usd=data["risk_usd"],
            horizon=data["horizon"],
            dte=data.get("dte"),
            open_interest=data.get("open_interest"),
            bid_price=data.get("bid_price"),
            ask_price=data.get("ask_price"),
            is_closing=data.get("is_closing", False),
            is_covered=data.get("is_covered", False),
        )


@dataclass(frozen=True)
class CritiqueVote:
    """Structured Round 2 cross-critique and vote on a peer's TradeProposal."""

    proposal_id: str
    voter_agent: str
    verdict: Verdict
    confidence: float
    critique: str
    rationale: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "proposal_id", _require_non_empty_str(self.proposal_id, "proposal_id")
        )
        object.__setattr__(
            self, "voter_agent", _normalize_agent_name(self.voter_agent)
        )
        object.__setattr__(self, "verdict", normalize_verdict(self.verdict))
        if isinstance(self.confidence, bool) or not isinstance(self.confidence, (int, float)):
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
            self, "critique", _require_non_empty_str(self.critique, "critique")
        )
        object.__setattr__(
            self, "rationale", _require_non_empty_str(self.rationale, "rationale")
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        default_voter_agent: str | None = None,
        enforce_voter_agent: bool = False,
        clamp_out_of_range_confidence: bool = True,
    ) -> CritiqueVote:
        if not isinstance(data, Mapping):
            raise ValueError(f"critique item must be a mapping, got {type(data).__name__}")
        required_keys = ("proposal_id", "verdict", "confidence", "critique", "rationale")
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise ValueError(f"CritiqueVote missing required fields: {', '.join(missing)}")
        if enforce_voter_agent:
            if default_voter_agent is None:
                raise ValueError(
                    "default_voter_agent is required when enforce_voter_agent=True"
                )
            voter: Any = default_voter_agent
        else:
            voter = data.get("voter_agent") or default_voter_agent
        raw_proposal_id = data["proposal_id"]
        if (
            raw_proposal_id is None
            or isinstance(raw_proposal_id, bool)
            or not isinstance(raw_proposal_id, (str, int))
        ):
            raise ValueError(
                f"proposal_id must be a non-empty string or integer, got {raw_proposal_id!r}"
            )
        proposal_id = _require_non_empty_str(str(raw_proposal_id), "proposal_id")
        raw_conf = data["confidence"]
        confidence = (
            clamp_confidence(raw_conf) if clamp_out_of_range_confidence else raw_conf
        )
        return cls(
            proposal_id=proposal_id,
            voter_agent=voter,  # type: ignore[arg-type]
            verdict=normalize_verdict(data["verdict"]),
            confidence=confidence,
            critique=data["critique"],
            rationale=data["rationale"],
        )


@dataclass(frozen=True)
class ProviderCallResult:
    """Result envelope for a single CLI provider invocation."""

    agent_name: str
    ok: bool
    parsed_payload: Any
    raw_output: str
    error: str | None
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_json_payload(text: str) -> Any:
    """Extract a JSON object or array from raw CLI output.

    Handles plain JSON, markdown code fences (```json ... ``` or ``` ... ```),
    and surrounding prose. Raises JSONExtractionError if no valid JSON object
    or array is present.
    """
    if not isinstance(text, str) or not text.strip():
        raise JSONExtractionError("Empty provider output; expected JSON payload")

    stripped = text.strip()

    # 1. Direct parse if the whole string is valid JSON object/array.
    try:
        direct = json.loads(stripped)
        if isinstance(direct, (dict, list)):
            return direct
    except json.JSONDecodeError:
        pass

    # 2. Markdown code fences (preferring ```json tagged blocks first).
    fenced_matches = list(_FENCED_BLOCK_RE.finditer(text))
    prioritized_blocks = sorted(
        fenced_matches,
        key=lambda m: 0 if m.group("lang").strip().lower() == "json" else 1,
    )
    for match in prioritized_blocks:
        body = match.group("body").strip()
        if not body:
            continue
        try:
            parsed = json.loads(body)
            if isinstance(parsed, (dict, list)):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Scan for top-level embedded JSON objects or arrays inside surrounding prose.
    #    Prefer dicts / non-empty lists of dicts over scalar lists (e.g. citations like [1]),
    #    then empty arrays (e.g. "no trades: []"), breaking ties by span length and position.
    decoder = json.JSONDecoder()
    candidates: list[tuple[int, int, int, Any]] = []
    idx = 0
    text_len = len(text)
    while idx < text_len:
        ch = text[idx]
        if ch not in "{[":
            idx += 1
            continue
        try:
            parsed, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            idx += 1
            continue
        if isinstance(parsed, (dict, list)):
            if isinstance(parsed, dict) or (
                isinstance(parsed, list)
                and len(parsed) > 0
                and all(isinstance(el, dict) for el in parsed)
            ):
                tier = 2
            elif isinstance(parsed, list) and len(parsed) == 0:
                tier = 1
            else:
                tier = 0
            candidates.append((tier, end - idx, idx, parsed))
            idx = end if end > idx else idx + 1
        else:
            idx += 1

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        return candidates[-1][3]

    preview = stripped[:160].replace("\n", " ")
    raise JSONExtractionError(
        f"Could not extract valid JSON object or array from output: {preview!r}"
    )


def parse_trade_proposals(
    raw_text: str,
    *,
    agent_name: str,
    enforce_agent_name: bool = True,
) -> list[TradeProposal]:
    """Extract and validate Round 1 TradeProposals from provider output."""
    normalized_agent = _normalize_agent_name(agent_name)
    payload = extract_json_payload(raw_text)

    if isinstance(payload, dict):
        if "proposals" not in payload or not isinstance(payload["proposals"], list):
            raise ValueError(
                "Expected JSON list of trade proposals or object with 'proposals' list"
            )
        items = payload["proposals"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError(f"Unexpected payload type for trade proposals: {type(payload).__name__}")

    return [
        TradeProposal.from_dict(
            item,
            default_agent_name=normalized_agent,
            enforce_agent_name=enforce_agent_name,
        )
        for item in items
    ]


def parse_critique_votes(
    raw_text: str,
    *,
    voter_agent: str,
    enforce_voter_agent: bool = True,
) -> list[CritiqueVote]:
    """Extract and validate Round 2 CritiqueVotes from provider output."""
    normalized_voter = _normalize_agent_name(voter_agent)
    payload = extract_json_payload(raw_text)

    if isinstance(payload, dict):
        if "votes" in payload and isinstance(payload["votes"], list):
            items: list[Any] = payload["votes"]
        elif "critiques" in payload and isinstance(payload["critiques"], list):
            items = payload["critiques"]
        elif "proposal_id" in payload:
            items = [payload]
        else:
            raise ValueError(
                "Expected JSON list of critique votes or object with 'votes'/'critiques' list"
            )
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError(f"Unexpected payload type for critique votes: {type(payload).__name__}")

    return [
        CritiqueVote.from_dict(
            item,
            default_voter_agent=normalized_voter,
            enforce_voter_agent=enforce_voter_agent,
            clamp_out_of_range_confidence=True,
        )
        for item in items
    ]


def build_pitch_prompt(
    snapshot: Mapping[str, Any],
    *,
    agent_name: str | None = None,
    max_proposals: int = 3,
) -> str:
    """Build the Round 1 (Pitch) prompt for a council agent."""
    if max_proposals < 1:
        raise ValueError("max_proposals must be >= 1")
    identity = _normalize_agent_name(agent_name) if agent_name else "council_agent"
    snapshot_json = json.dumps(dict(snapshot), indent=2, sort_keys=True, default=str)

    return (
        f"You are `{identity}`, a member of the 3-agent Trading Council (Round 1: Pitch).\n"
        "Analyze the portfolio and market snapshot below and propose high-conviction, "
        "risk-defined trade ideas that obey all Trading Council hard limits:\n"
        "- Never trade GOOGL or GOOG (shares or options).\n"
        "- Use valid sleeves: active, long_term, experimental.\n"
        "- Use valid instruments: stock, long_option, debit_spread, credit_spread, short_option, short_stock.\n"
        "- Include explicit entry_price, stop_price, target_price, notional_usd, risk_usd, and horizon.\n"
        f"- Emit at most {max_proposals} proposals. If there is no clear edge, return an empty JSON array `[]`.\n\n"
        "Portfolio & Market Snapshot:\n"
        f"```json\n{snapshot_json}\n```\n\n"
        "Respond ONLY with a valid JSON array of objects (no extra prose) matching this schema:\n"
        "[\n"
        "  {\n"
        f'    "agent_name": "{identity}",\n'
        '    "ticker": "NVDA",\n'
        '    "side": "buy",\n'
        '    "sleeve": "active",\n'
        '    "instrument": "stock",\n'
        '    "thesis": "Concise catalyst and risk/reward thesis",\n'
        '    "entry_price": 125.0,\n'
        '    "stop_price": 118.0,\n'
        '    "target_price": 140.0,\n'
        '    "notional_usd": 150.0,\n'
        '    "risk_usd": 15.0,\n'
        '    "horizon": "5-10 trading days",\n'
        '    "dte": null,\n'
        '    "open_interest": null,\n'
        '    "bid_price": null,\n'
        '    "ask_price": null,\n'
        '    "is_closing": false,\n'
        '    "is_covered": false\n'
        "  }\n"
        "]\n"
    )


def _normalize_peer_proposals(
    voter_agent: str,
    proposals: Sequence[TradeProposal | Mapping[str, Any]] | Mapping[str, TradeProposal | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize proposals and exclude any authored by ``voter_agent``."""
    voter = _normalize_agent_name(voter_agent)
    normalized: list[dict[str, Any]] = []

    if isinstance(proposals, Mapping):
        entries: list[tuple[str, TradeProposal | Mapping[str, Any]]] = [
            (str(pid), prop) for pid, prop in proposals.items()
        ]
    else:
        entries = []
        for idx, prop in enumerate(proposals):
            if isinstance(prop, Mapping) and prop.get("proposal_id"):
                pid = str(prop["proposal_id"])
            else:
                agent = (
                    prop.agent_name
                    if isinstance(prop, TradeProposal)
                    else str(prop.get("agent_name", "unknown"))
                )
                ticker = (
                    prop.ticker
                    if isinstance(prop, TradeProposal)
                    else str(prop.get("ticker", "UNKNOWN"))
                )
                pid = f"{agent.strip().lower()}:{idx}:{ticker.strip().upper()}"
            entries.append((pid, prop))

    for pid, prop in entries:
        if isinstance(prop, TradeProposal):
            item = prop.to_dict()
        elif isinstance(prop, Mapping):
            item = dict(prop)
        else:
            raise ValueError(f"Unsupported proposal entry type: {type(prop).__name__}")

        author = str(item.get("agent_name", "")).strip().lower()
        if author == voter:
            continue
        item["proposal_id"] = pid
        normalized.append(item)

    return normalized


def build_critique_prompt(
    voter_agent: str,
    proposals: Sequence[TradeProposal | Mapping[str, Any]] | Mapping[str, TradeProposal | Mapping[str, Any]],
    *,
    snapshot: Mapping[str, Any] | None = None,
) -> str:
    """Build the Round 2 (Cross-Critique & Vote) prompt excluding the voter's own proposals."""
    voter = _normalize_agent_name(voter_agent)
    peer_proposals = _normalize_peer_proposals(voter, proposals)
    proposals_json = json.dumps(peer_proposals, indent=2, sort_keys=True, default=str)

    snapshot_section = ""
    if snapshot is not None:
        snapshot_json = json.dumps(dict(snapshot), indent=2, sort_keys=True, default=str)
        snapshot_section = (
            "\nPortfolio & Market Snapshot:\n"
            f"```json\n{snapshot_json}\n```\n"
        )

    return (
        f"You are `{voter}`, participating in Round 2 (Cross-Critique & Vote) of the Trading Council.\n"
        "Red-team every peer proposal below for hidden risks, sizing/policy flaws, weak catalysts, "
        "or poor risk/reward. Do NOT rubber-stamp.\n"
        "For each proposal, issue a verdict of `APPROVE`, `REVISE`, or `REJECT` and a confidence "
        "score between 0.0 and 1.0.\n"
        f"{snapshot_section}\n"
        "Peer Proposals to Critique:\n"
        f"```json\n{proposals_json}\n```\n\n"
        "Respond ONLY with a valid JSON array of objects (no extra prose) matching this schema:\n"
        "[\n"
        "  {\n"
        '    "proposal_id": "<exact proposal_id from above>",\n'
        f'    "voter_agent": "{voter}",\n'
        '    "verdict": "APPROVE | REVISE | REJECT",\n'
        '    "confidence": 0.75,\n'
        '    "critique": "Specific red-team critique of risks or assumptions",\n'
        '    "rationale": "Why this verdict is warranted"\n'
        "  }\n"
        "]\n"
    )


def default_command_executor(
    cmd: Sequence[str],
    input_text: str | None,
    timeout_seconds: float,
) -> subprocess.CompletedProcess[str]:
    """Execute a CLI command via subprocess.run with captured text output."""
    return subprocess.run(
        list(cmd),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )


class CLIProviderRunner:
    """Subprocess-backed runner for the 3 council CLI providers (gemini, codex, claude).

    Supports injectable ``command_executor`` for deterministic unit tests and
    guarantees graceful error capture without raising unhandled exceptions.
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 120.0,
        command_executor: CommandExecutor | None = None,
        providers: Sequence[str] = SUPPORTED_PROVIDERS,
        extra_args: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.timeout_seconds = _require_finite_float(
            timeout_seconds, "timeout_seconds", allow_zero=False
        )
        self.command_executor: CommandExecutor = (
            command_executor or default_command_executor
        )
        normalized_providers = tuple(_normalize_agent_name(p) for p in providers)
        for provider in normalized_providers:
            if provider not in SUPPORTED_PROVIDERS:
                raise ValueError(
                    f"Unsupported provider {provider!r}; expected one of {SUPPORTED_PROVIDERS}"
                )
        self.providers = normalized_providers
        self.extra_args: dict[str, tuple[str, ...]] = {
            _normalize_agent_name(k): tuple(v)
            for k, v in (extra_args or {}).items()
        }

    def build_command(self, agent_name: str, prompt: str) -> tuple[list[str], str | None]:
        """Return ``(argv, stdin_text)`` for the given CLI provider."""
        provider = _normalize_agent_name(agent_name)
        extra = list(self.extra_args.get(provider, ()))
        if provider == "gemini":
            gemini_bin = os.environ.get("TRADING_COUNCIL_GEMINI_BIN", "").strip() or "gemini"
            agy_defaults = (
                ["--effort", "low", "--disable-slash-commands", "--output-format", "text"]
                if os.path.basename(gemini_bin) == "agy"
                else []
            )
            return [gemini_bin, *agy_defaults, *extra, "-p", prompt], None
        if provider == "codex":
            return ["codex", "exec", *extra, "-"], prompt
        if provider == "claude":
            return ["claude", *extra, "-p", prompt], None
        raise ValueError(
            f"Unsupported provider {agent_name!r}; expected one of {SUPPORTED_PROVIDERS}"
        )

    def invoke(
        self,
        agent_name: str,
        prompt: str,
        *,
        parser: Callable[[str], Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        """Invoke a single CLI provider and parse its output with graceful error capture."""
        start = time.monotonic()
        try:
            effective_timeout = (
                self.timeout_seconds
                if timeout_seconds is None
                else _require_finite_float(
                    timeout_seconds, "timeout_seconds", allow_zero=False
                )
            )
            provider = _normalize_agent_name(agent_name)
            cmd, stdin_text = self.build_command(provider, prompt)
        except Exception as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            return ProviderCallResult(
                agent_name=str(agent_name).strip().lower() if isinstance(agent_name, str) else str(agent_name),
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=str(exc),
                duration_ms=duration_ms,
            )

        try:
            completed = self.command_executor(cmd, stdin_text, effective_timeout)
        except subprocess.TimeoutExpired as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            raw = ""
            if isinstance(exc.stdout, bytes):
                raw = exc.stdout.decode("utf-8", errors="replace")
            elif isinstance(exc.stdout, str):
                raw = exc.stdout
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output=raw,
                error=f"{provider} CLI timed out after {effective_timeout}s",
                duration_ms=duration_ms,
            )
        except FileNotFoundError as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=f"{provider} CLI binary not found: {exc}",
                duration_ms=duration_ms,
            )
        except Exception as exc:
            duration_ms = round((time.monotonic() - start) * 1000.0, 3)
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=f"{provider} CLI execution failed: {exc}",
                duration_ms=duration_ms,
            )

        duration_ms = round((time.monotonic() - start) * 1000.0, 3)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""

        if completed.returncode != 0:
            err_detail = stderr.strip() or stdout.strip() or "no error output"
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output=stdout,
                error=f"{provider} CLI exited with code {completed.returncode}: {err_detail}",
                duration_ms=duration_ms,
            )

        if parser is None:
            try:
                parsed = extract_json_payload(stdout)
            except Exception as exc:
                return ProviderCallResult(
                    agent_name=provider,
                    ok=False,
                    parsed_payload=None,
                    raw_output=stdout,
                    error=f"Failed to parse {provider} output: {exc}",
                    duration_ms=duration_ms,
                )
            return ProviderCallResult(
                agent_name=provider,
                ok=True,
                parsed_payload=parsed,
                raw_output=stdout,
                error=None,
                duration_ms=duration_ms,
            )

        try:
            parsed = parser(stdout)
        except Exception as exc:
            return ProviderCallResult(
                agent_name=provider,
                ok=False,
                parsed_payload=None,
                raw_output=stdout,
                error=f"Failed to parse {provider} output: {exc}",
                duration_ms=duration_ms,
            )

        return ProviderCallResult(
            agent_name=provider,
            ok=True,
            parsed_payload=parsed,
            raw_output=stdout,
            error=None,
            duration_ms=duration_ms,
        )

    def run_pitch(
        self,
        agent_name: str,
        snapshot: Mapping[str, Any],
        *,
        max_proposals: int = 3,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        """Run Round 1 (Pitch) for a single agent."""
        prompt = build_pitch_prompt(
            snapshot,
            agent_name=agent_name,
            max_proposals=max_proposals,
        )
        return self.invoke(
            agent_name,
            prompt,
            parser=lambda text: parse_trade_proposals(text, agent_name=agent_name),
            timeout_seconds=timeout_seconds,
        )

    def run_critique(
        self,
        voter_agent: str,
        proposals: Sequence[TradeProposal | Mapping[str, Any]] | Mapping[str, TradeProposal | Mapping[str, Any]],
        *,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> ProviderCallResult:
        """Run Round 2 (Cross-Critique & Vote) for a single agent on peer proposals."""
        voter = _normalize_agent_name(voter_agent)
        if voter not in SUPPORTED_PROVIDERS:
            return ProviderCallResult(
                agent_name=voter,
                ok=False,
                parsed_payload=None,
                raw_output="",
                error=f"Unsupported provider {voter_agent!r}; expected one of {SUPPORTED_PROVIDERS}",
                duration_ms=0.0,
            )
        peer_proposals = _normalize_peer_proposals(voter, proposals)
        if not peer_proposals:
            return ProviderCallResult(
                agent_name=voter,
                ok=True,
                parsed_payload=[],
                raw_output="",
                error=None,
                duration_ms=0.0,
            )

        prompt = build_critique_prompt(voter, peer_proposals, snapshot=snapshot)
        return self.invoke(
            voter,
            prompt,
            parser=lambda text: parse_critique_votes(text, voter_agent=voter),
            timeout_seconds=timeout_seconds,
        )

    def run_all_pitches(
        self,
        snapshot: Mapping[str, Any],
        *,
        max_proposals: int = 3,
        timeout_seconds: float | None = None,
        parallel: bool = True,
    ) -> dict[str, ProviderCallResult]:
        """Run Round 1 pitches across all configured providers."""
        if not parallel or len(self.providers) <= 1:
            return {
                provider: self.run_pitch(
                    provider,
                    snapshot,
                    max_proposals=max_proposals,
                    timeout_seconds=timeout_seconds,
                )
                for provider in self.providers
            }
        with ThreadPoolExecutor(max_workers=len(self.providers)) as pool:
            futures = {
                provider: pool.submit(
                    self.run_pitch,
                    provider,
                    snapshot,
                    max_proposals=max_proposals,
                    timeout_seconds=timeout_seconds,
                )
                for provider in self.providers
            }
            return {provider: fut.result() for provider, fut in futures.items()}

    def run_all_critiques(
        self,
        proposals: Sequence[TradeProposal | Mapping[str, Any]] | Mapping[str, TradeProposal | Mapping[str, Any]],
        *,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
        parallel: bool = True,
    ) -> dict[str, ProviderCallResult]:
        """Run Round 2 critiques across all configured providers."""
        if not parallel or len(self.providers) <= 1:
            return {
                provider: self.run_critique(
                    provider,
                    proposals,
                    snapshot=snapshot,
                    timeout_seconds=timeout_seconds,
                )
                for provider in self.providers
            }
        with ThreadPoolExecutor(max_workers=len(self.providers)) as pool:
            futures = {
                provider: pool.submit(
                    self.run_critique,
                    provider,
                    proposals,
                    snapshot=snapshot,
                    timeout_seconds=timeout_seconds,
                )
                for provider in self.providers
            }
            return {provider: fut.result() for provider, fut in futures.items()}
