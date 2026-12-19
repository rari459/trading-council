"""Ledger reconciler and OPS v1 checkpoint validator.

Compares data.json, journal/fills.csv, and journal/review-log.csv for
consistency, and validates OPS v1 checkpoint strings per docs/operations-runbook.md.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence


VALID_OPS_AGENTS = frozenset({"Claude", "ChatGPT"})
VALID_OPS_PHASES = frozenset(
    {"debate", "research", "risk", "exit-coverage", "reconciliation", "audit"}
)
VALID_OPS_STATUSES = frozenset({"PASS", "NO_CHANGE", "FAIL", "UNKNOWN", "RECOVERED"})
REQUIRED_OPS_KEYS = (
    "agent",
    "phase",
    "slot",
    "attempt",
    "status",
    "evidence",
    "blocker",
    "next",
)
VALID_REVIEW_STATUSES = frozenset({"open", "fixed", "verified"})

_PREFIX_RE = re.compile(r"^\[(Claude|ChatGPT)\]\s*")
_SUFFIX_RE = re.compile(r"\s*[—–-]{1,2}\s*(Claude|ChatGPT)\s*$")


@dataclass(frozen=True)
class OpsCheckpoint:
    """Parsed OPS v1 checkpoint fields."""

    agent: str
    phase: str
    slot: str
    attempt: int
    status: str
    evidence: str
    blocker: str
    next_action: str
    signed: bool = False


@dataclass(frozen=True)
class OpsValidationResult:
    """Result of validating an OPS v1 checkpoint string."""

    valid: bool
    checkpoint: OpsCheckpoint | None
    errors: tuple[str, ...] = field(default_factory=tuple)


def validate_ops_checkpoint(text: str, require_signature: bool = False) -> OpsValidationResult:
    """Validate an OPS v1 checkpoint string against docs/operations-runbook.md."""
    errors: list[str] = []
    raw = text.strip()
    if not raw:
        return OpsValidationResult(valid=False, checkpoint=None, errors=("Empty checkpoint string.",))

    prefix_agent: str | None = None
    suffix_agent: str | None = None

    m_pre = _PREFIX_RE.match(raw)
    if m_pre:
        prefix_agent = m_pre.group(1)
        raw = raw[m_pre.end():].strip()

    m_suf = _SUFFIX_RE.search(raw)
    if m_suf:
        suffix_agent = m_suf.group(1)
        raw = raw[: m_suf.start()].strip()

    signed = prefix_agent is not None and suffix_agent is not None
    if (prefix_agent is None) != (suffix_agent is None):
        errors.append("Partial signature: both [Agent] prefix and — Agent suffix are required when signed.")
    if require_signature and not signed:
        errors.append("Missing required [Agent] prefix and — Agent signature.")

    parts = [p.strip() for p in raw.split("|")]
    if not parts or parts[0] != "OPS v1":
        errors.append("Checkpoint must start with 'OPS v1'.")
        return OpsValidationResult(valid=False, checkpoint=None, errors=tuple(errors))

    kv: dict[str, str] = {}
    for part in parts[1:]:
        if "=" not in part:
            errors.append(f"Malformed segment (missing '='): {part!r}")
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in kv:
            errors.append(f"Duplicate key: {k!r}")
        kv[k] = v

    for req in REQUIRED_OPS_KEYS:
        if req not in kv or not kv[req]:
            errors.append(f"Missing or empty required field: {req!r}")

    agent = kv.get("agent", "")
    if agent and agent not in VALID_OPS_AGENTS:
        errors.append(f"Invalid agent {agent!r}; expected one of {sorted(VALID_OPS_AGENTS)}.")

    if prefix_agent and agent and prefix_agent != agent:
        errors.append(f"Prefix agent {prefix_agent!r} does not match agent={agent!r}.")
    if suffix_agent and agent and suffix_agent != agent:
        errors.append(f"Signature agent {suffix_agent!r} does not match agent={agent!r}.")

    phase = kv.get("phase", "")
    if phase and phase not in VALID_OPS_PHASES:
        errors.append(f"Invalid phase {phase!r}; expected one of {sorted(VALID_OPS_PHASES)}.")

    slot = kv.get("slot", "")
    if slot:
        try:
            datetime.fromisoformat(slot.replace("Z", "+00:00"))
        except ValueError:
            errors.append(f"Invalid ISO-8601 slot {slot!r}.")

    attempt_raw = kv.get("attempt", "")
    attempt_val = 0
    if attempt_raw:
        try:
            attempt_val = int(attempt_raw)
            if attempt_val < 1:
                errors.append(f"attempt must be >= 1, got {attempt_val}.")
        except ValueError:
            errors.append(f"Invalid integer attempt {attempt_raw!r}.")

    status = kv.get("status", "")
    if status and status not in VALID_OPS_STATUSES:
        errors.append(f"Invalid status {status!r}; expected one of {sorted(VALID_OPS_STATUSES)}.")

    if errors:
        return OpsValidationResult(valid=False, checkpoint=None, errors=tuple(errors))

    checkpoint = OpsCheckpoint(
        agent=agent,
        phase=phase,
        slot=slot,
        attempt=attempt_val,
        status=status,
        evidence=kv["evidence"],
        blocker=kv["blocker"],
        next_action=kv["next"],
        signed=signed,
    )
    return OpsValidationResult(valid=True, checkpoint=checkpoint, errors=())


@dataclass(frozen=True)
class Discrepancy:
    """A single reconciliation finding across data.json, fills.csv, and review-log.csv."""

    category: str
    severity: str  # "error" or "warning"
    message: str


@dataclass(frozen=True)
class ReconciliationReport:
    """Structured output of reconciling council records."""

    clean: bool
    discrepancies: tuple[Discrepancy, ...]
    fills_checked: int
    positions_checked: int
    review_open_count: int
    review_fixed_count: int
    review_verified_count: int


class Reconciler:
    """Deterministic, read-only reconciler for data.json, fills.csv, and review-log.csv."""

    def reconcile_files(
        self,
        data_json_path: str | Path,
        fills_csv_path: str | Path,
        review_log_csv_path: str | Path,
    ) -> ReconciliationReport:
        with open(data_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        with open(fills_csv_path, "r", encoding="utf-8", newline="") as f:
            fills = list(csv.DictReader(f))
        with open(review_log_csv_path, "r", encoding="utf-8", newline="") as f:
            review_rows = list(csv.DictReader(f))
        return self.reconcile(data, fills, review_rows)

    def reconcile(
        self,
        data: Mapping[str, Any],
        fills: Sequence[Mapping[str, Any]],
        review_rows: Sequence[Mapping[str, Any]],
    ) -> ReconciliationReport:
        discrepancies: list[Discrepancy] = []

        positions = data.get("positions", [])
        closed = data.get("closed", [])
        trades = data.get("trades", [])

        open_tickers = {str(p.get("ticker", "")).upper() for p in positions}
        closed_keys = {
            (str(c.get("ticker", "")).upper(), str(c.get("closed", ""))) for c in closed
        }
        trade_keys = {
            (str(t.get("ticker", "")).upper(), str(t.get("date", ""))) for t in trades
        }

        # 1. Check non-cash-parking fills against data.json
        for idx, fill in enumerate(fills, start=1):
            strategy = str(fill.get("strategy", "")).strip().lower()
            ticker = str(fill.get("ticker", "")).strip().upper()
            side = str(fill.get("side", "")).strip().lower()
            fill_date = str(fill.get("date", "")).strip()

            if strategy == "cash parking" or ticker == "SGOV":
                continue

            if side == "sell":
                if (ticker, fill_date) not in closed_keys:
                    discrepancies.append(
                        Discrepancy(
                            category="missing_closed_trade",
                            severity="error",
                            message=(
                                f"Fill #{idx} ({fill_date} sell {ticker}) not found in "
                                f"data.json['closed']."
                            ),
                        )
                    )
            elif side == "buy":
                if ticker not in open_tickers and (ticker, fill_date) not in trade_keys:
                    discrepancies.append(
                        Discrepancy(
                            category="missing_buy_record",
                            severity="error",
                            message=(
                                f"Fill #{idx} ({fill_date} buy {ticker}) not found in "
                                f"data.json['positions'] or data.json['trades']."
                            ),
                        )
                    )

        # 2. Check internal arithmetic consistency of data.json positions
        for pos in positions:
            ticker = str(pos.get("ticker", "")).upper()
            try:
                shares = float(pos.get("shares", 0.0))
                price = float(pos.get("price", 0.0))
                value = float(pos.get("value", 0.0))
            except (TypeError, ValueError):
                discrepancies.append(
                    Discrepancy(
                        category="invalid_position_number",
                        severity="error",
                        message=f"Position {ticker} has non-numeric shares/price/value.",
                    )
                )
                continue
            expected_val = shares * price
            if abs(expected_val - value) > 0.50:
                discrepancies.append(
                    Discrepancy(
                        category="position_value_mismatch",
                        severity="warning",
                        message=(
                            f"Position {ticker} value ${value:.2f} differs from "
                            f"shares*price (${expected_val:.2f})."
                        ),
                    )
                )

        # 3. Validate review-log.csv statuses and tally open/fixed/verified
        open_count = 0
        fixed_count = 0
        verified_count = 0
        for idx, row in enumerate(review_rows, start=1):
            status = str(row.get("status", "")).strip().lower()
            if status not in VALID_REVIEW_STATUSES:
                discrepancies.append(
                    Discrepancy(
                        category="invalid_review_status",
                        severity="error",
                        message=f"review-log row #{idx} has invalid status {status!r}.",
                    )
                )
            elif status == "open":
                open_count += 1
            elif status == "fixed":
                fixed_count += 1
            elif status == "verified":
                verified_count += 1

        has_errors = any(d.severity == "error" for d in discrepancies)
        return ReconciliationReport(
            clean=not has_errors,
            discrepancies=tuple(discrepancies),
            fills_checked=len(fills),
            positions_checked=len(positions),
            review_open_count=open_count,
            review_fixed_count=fixed_count,
            review_verified_count=verified_count,
        )
