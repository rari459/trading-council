"""Deep Research Toolkit and structured citation models for Trading Council v3.

Wraps the read-only research helpers exposed by ``RobinhoodMCPConnector`` behind
a structural ``ResearchConnectorProtocol`` so tests and offline pipelines can
inject lightweight mocks with zero network I/O. Every successful tool invocation
captures a ``ResearchCitation`` with tool name, symbol, UTC ISO8601 timestamp,
extracted key metrics, and a concise summary; any ``MCPConnectorError`` or
``MCPTransportError`` degrades gracefully per tool and is recorded in
``ResearchPacket.errors``.

Domain isolation: zero ``neuros`` imports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from src.connectors.robinhood_mcp import MCPConnectorError, MCPTransportError

DEFAULT_CITATION_SOURCE = "robinhood_mcp"

VALID_RED_TEAM_FOCUSES: frozenset[str] = frozenset(
    {"all", "fundamentals", "technicals", "catalysts", "governance"}
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


def _normalize_symbol(symbol: Any, *, allow_empty: bool = False) -> str:
    if symbol is None:
        if allow_empty:
            return ""
        raise ValueError("symbol must be a non-empty string.")
    if not isinstance(symbol, str):
        raise ValueError("symbol must be a string.")
    cleaned = symbol.strip().upper()
    if not cleaned and not allow_empty:
        raise ValueError("symbol must be a non-empty string.")
    return cleaned


def _normalize_symbols_list(symbols: str | Sequence[str]) -> list[str]:
    if isinstance(symbols, str):
        return [_normalize_symbol(symbols)]
    if isinstance(symbols, Sequence) and not isinstance(symbols, (bytes, bytearray)):
        normalized = list(dict.fromkeys(_normalize_symbol(sym) for sym in symbols))
        if not normalized:
            raise ValueError("symbols must contain at least one non-empty ticker.")
        return normalized
    raise ValueError("symbols must be a ticker string or a sequence of ticker strings.")


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _first_float(mapping: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        if key in mapping:
            num = _to_finite_float(mapping[key])
            if num is not None:
                return num
    return None


def _first_str(mapping: Mapping[str, Any], keys: Sequence[str], default: str = "") -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _format_metric_value(value: Any) -> str:
    if isinstance(value, float):
        if abs(value) >= 1_000_000_000:
            return f"{value / 1_000_000_000:.2f}B"
        if abs(value) >= 1_000_000:
            return f"{value / 1_000_000:.2f}M"
        return f"{value:.4g}"
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value[:5])
    return str(value)


@runtime_checkable
class ResearchConnectorProtocol(Protocol):
    """Structural protocol for read-only Robinhood MCP research helpers."""

    def get_financials(
        self,
        symbol: str,
        period: str = "quarterly",
        limit: int = 4,
    ) -> dict[str, Any] | list[dict[str, Any]]: ...

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]: ...

    def get_sec_filing_index(
        self,
        symbol: str,
        form_types: str | Sequence[str] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]: ...

    def get_sec_filing_facts(
        self,
        symbol: str,
        filing_id: str | None = None,
        concept: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]: ...

    def get_earnings_calendar(
        self,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_earnings_results(
        self,
        symbol: str,
        limit: int = 4,
    ) -> list[dict[str, Any]]: ...

    def get_equity_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]: ...

    def get_index_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]: ...

    def get_equity_quotes(self, symbols: str | Sequence[str]) -> list[dict[str, Any]]: ...

    def get_option_chains(
        self,
        symbol: str,
        expiration_date: str | None = None,
        option_type: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]: ...

    def run_scan(
        self,
        criteria: dict[str, Any] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]: ...

    def get_politician_trades(
        self,
        symbol: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...


@dataclass
class ResearchCitation:
    """Structured evidence citation captured from a single research tool call."""

    tool: str
    symbol: str
    captured_at: str
    key_metrics: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    source: str = DEFAULT_CITATION_SOURCE

    def __post_init__(self) -> None:
        self.tool = _require_non_empty_str(self.tool, "tool")
        self.symbol = _normalize_symbol(self.symbol, allow_empty=True)
        self.captured_at = _require_non_empty_str(self.captured_at, "captured_at")
        if not isinstance(self.key_metrics, dict):
            raise ValueError("key_metrics must be a dict.")
        self.key_metrics = dict(self.key_metrics)
        if not isinstance(self.summary, str):
            raise ValueError("summary must be a string.")
        self.summary = self.summary.strip()
        self.source = _require_non_empty_str(self.source, "source")

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "symbol": self.symbol,
            "captured_at": self.captured_at,
            "key_metrics": dict(self.key_metrics),
            "summary": self.summary,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ResearchCitation:
        if not isinstance(payload, Mapping):
            raise ValueError("ResearchCitation payload must be a mapping.")
        return cls(
            tool=payload.get("tool"),  # type: ignore[arg-type]
            symbol=payload.get("symbol", ""),  # type: ignore[arg-type]
            captured_at=payload.get("captured_at"),  # type: ignore[arg-type]
            key_metrics=dict(payload.get("key_metrics") or {}),
            summary=str(payload.get("summary", "") or ""),
            source=payload.get("source") or DEFAULT_CITATION_SOURCE,  # type: ignore[arg-type]
        )


@dataclass
class ResearchPacket:
    """Desk-level research bundle containing raw payloads, citations, and tool errors."""

    desk_id: str
    symbol: str
    citations: list[ResearchCitation] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.desk_id = _require_non_empty_str(self.desk_id, "desk_id")
        self.symbol = _normalize_symbol(self.symbol, allow_empty=True)
        if not isinstance(self.citations, list):
            raise ValueError("citations must be a list.")
        if not isinstance(self.data, dict):
            raise ValueError("data must be a dict.")
        if not isinstance(self.errors, list):
            raise ValueError("errors must be a list.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "desk_id": self.desk_id,
            "symbol": self.symbol,
            "citations": [c.to_dict() for c in self.citations],
            "data": dict(self.data),
            "errors": [dict(err) for err in self.errors],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ResearchPacket:
        if not isinstance(payload, Mapping):
            raise ValueError("ResearchPacket payload must be a mapping.")
        raw_citations = payload.get("citations") or []
        if not isinstance(raw_citations, list):
            raise ValueError("citations must be a list.")
        citations = [
            c if isinstance(c, ResearchCitation) else ResearchCitation.from_dict(c)
            for c in raw_citations
        ]
        raw_data = payload.get("data") or {}
        if not isinstance(raw_data, Mapping):
            raise ValueError("data must be a mapping.")
        raw_errors = payload.get("errors") or []
        if not isinstance(raw_errors, list):
            raise ValueError("errors must be a list.")
        errors = [
            {str(k): str(v) for k, v in err.items()}
            for err in raw_errors
            if isinstance(err, Mapping)
        ]
        return cls(
            desk_id=payload.get("desk_id"),  # type: ignore[arg-type]
            symbol=payload.get("symbol", ""),  # type: ignore[arg-type]
            citations=citations,
            data=dict(raw_data),
            errors=errors,
        )

    def format_for_prompt(self, *, max_chars: int | None = None) -> str:
        """Render a structured prompt block summarizing citations and partial errors."""
        target = self.symbol or "MARKET"
        lines: list[str] = [
            f"## Research Packet [{self.desk_id}] — {target}",
            f"Citations captured: {len(self.citations)} | Tool errors: {len(self.errors)}",
        ]

        if self.citations:
            lines.append("")
            lines.append("### Evidence Citations")
            for idx, citation in enumerate(self.citations, start=1):
                sym_tag = citation.symbol or target
                lines.append(
                    f"{idx}. [{citation.tool}] ({sym_tag}, {citation.captured_at}, "
                    f"source={citation.source}): {citation.summary or 'No summary'}"
                )
                if citation.key_metrics:
                    metrics_str = ", ".join(
                        f"{k}={_format_metric_value(v)}"
                        for k, v in citation.key_metrics.items()
                    )
                    lines.append(f"   Metrics: {metrics_str}")
        else:
            lines.append("")
            lines.append("### Evidence Citations")
            lines.append("None captured.")

        if self.errors:
            lines.append("")
            lines.append("### Unavailable / Failed Tools")
            for err in self.errors:
                tool_name = err.get("tool", "unknown_tool")
                sym_tag = err.get("symbol", target)
                err_msg = err.get("error", "Unknown error")
                lines.append(f"- {tool_name} ({sym_tag}): {err_msg}")

        rendered = "\n".join(lines)
        if max_chars is not None:
            if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
                raise ValueError("max_chars must be a positive integer when provided.")
            if len(rendered) > max_chars:
                suffix = "... [truncated]"
                if max_chars <= len(suffix):
                    return rendered[:max_chars]
                return rendered[: max_chars - len(suffix)].rstrip() + suffix
        return rendered


# ------------------------------------------------------------------
# Per-tool metric extractors
# ------------------------------------------------------------------


def _extract_financials_metrics(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    records: list[dict[str, Any]]
    if isinstance(payload, list):
        records = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        nested = None
        for key in ("financials", "statements", "results", "items"):
            if isinstance(payload.get(key), list):
                nested = [item for item in payload[key] if isinstance(item, dict)]
                break
        records = nested if nested is not None else [payload]
    else:
        records = []

    metrics: dict[str, Any] = {"statement_count": len(records)}
    if records:
        latest = records[0]
        period = _first_str(latest, ("period", "fiscal_period", "fiscal_date", "date", "end_date"))
        if period:
            metrics["latest_period"] = period
        for metric_name, candidate_keys in (
            ("revenue", ("revenue", "total_revenue", "revenues")),
            ("net_income", ("net_income", "netIncome")),
            ("eps", ("eps", "diluted_eps", "basic_eps")),
            ("free_cash_flow", ("free_cash_flow", "fcf")),
            ("total_debt", ("total_debt", "debt")),
            ("cash", ("cash", "cash_and_equivalents", "cash_and_short_term_investments")),
        ):
            val = _first_float(latest, candidate_keys)
            if val is not None:
                metrics[metric_name] = val

    period_label = f" (latest {metrics['latest_period']})" if "latest_period" in metrics else ""
    summary = f"Retrieved {len(records)} financial statement record(s){period_label}."
    return metrics, summary


def _extract_fundamentals_metrics(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    metrics: dict[str, Any] = {}
    if isinstance(payload, dict):
        for metric_name, candidate_keys in (
            ("market_cap", ("market_cap", "marketCap")),
            ("pe_ratio", ("pe_ratio", "peRatio", "pe")),
            ("pb_ratio", ("pb_ratio", "pbRatio", "price_to_book")),
            ("dividend_yield", ("dividend_yield", "dividendYield")),
            ("debt_to_equity", ("debt_to_equity", "debtToEquity")),
            ("roe", ("roe", "return_on_equity")),
            ("high_52_weeks", ("high_52_weeks", "week_52_high")),
            ("low_52_weeks", ("low_52_weeks", "week_52_low")),
        ):
            val = _first_float(payload, candidate_keys)
            if val is not None:
                metrics[metric_name] = val

        for str_name, candidate_keys in (
            ("sector", ("sector",)),
            ("industry", ("industry",)),
        ):
            val_str = _first_str(payload, candidate_keys)
            if val_str:
                metrics[str_name] = val_str

    parts: list[str] = []
    if "market_cap" in metrics:
        parts.append(f"mkt_cap={_format_metric_value(metrics['market_cap'])}")
    if "pe_ratio" in metrics:
        parts.append(f"P/E={_format_metric_value(metrics['pe_ratio'])}")
    if "sector" in metrics:
        parts.append(f"sector={metrics['sector']}")
    detail = ", ".join(parts) if parts else f"{len(payload) if isinstance(payload, dict) else 0} fields"
    return metrics, f"Retrieved equity fundamentals ({detail})."


def _extract_sec_index_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    filings = [item for item in payload if isinstance(item, dict)]
    forms = list(
        dict.fromkeys(
            _first_str(f, ("form_type", "form", "type")).upper()
            for f in filings
            if _first_str(f, ("form_type", "form", "type"))
        )
    )
    metrics: dict[str, Any] = {"filing_count": len(filings)}
    if forms:
        metrics["form_types"] = forms[:5]
        metrics["latest_form"] = forms[0]
    if filings:
        latest_date = _first_str(filings[0], ("filing_date", "filed_at", "date", "report_date"))
        if latest_date:
            metrics["latest_filing_date"] = latest_date
    latest_desc = (
        f"; latest {metrics.get('latest_form', 'filing')}"
        + (f" on {metrics['latest_filing_date']}" if "latest_filing_date" in metrics else "")
        if filings
        else ""
    )
    return metrics, f"Indexed {len(filings)} SEC filing(s){latest_desc}."


def _extract_sec_facts_metrics(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    if isinstance(payload, list):
        items = [item for item in payload if isinstance(item, dict)]
        concepts = list(
            dict.fromkeys(
                _first_str(item, ("concept", "tag", "metric", "name"))
                for item in items
                if _first_str(item, ("concept", "tag", "metric", "name"))
            )
        )
        metrics: dict[str, Any] = {"fact_count": len(items)}
        if concepts:
            metrics["concepts"] = concepts[:5]
        return metrics, f"Retrieved {len(items)} structured SEC XBRL fact(s)."

    if isinstance(payload, dict):
        nested_facts = payload.get("facts")
        if isinstance(nested_facts, list):
            return _extract_sec_facts_metrics(nested_facts)
        if isinstance(nested_facts, dict):
            keys = list(nested_facts.keys())
            metrics = {"fact_count": len(keys), "concepts": keys[:5]}
            return metrics, f"Retrieved {len(keys)} SEC XBRL fact group(s)."
        keys = [k for k in payload.keys() if k not in ("symbol", "cik", "entity_name")]
        metrics = {"fact_count": len(keys)}
        if keys:
            metrics["concepts"] = keys[:5]
        return metrics, f"Retrieved SEC filing facts ({len(keys)} field(s))."

    return {"fact_count": 0}, "Retrieved SEC filing facts (empty)."


def _extract_earnings_results_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    rows = [item for item in payload if isinstance(item, dict)]
    metrics: dict[str, Any] = {"quarters_count": len(rows)}
    beats = 0
    for row in rows:
        actual = _first_float(row, ("eps_actual", "actual_eps", "actual"))
        est = _first_float(row, ("eps_estimate", "estimated_eps", "estimate"))
        if actual is not None and est is not None and actual > est:
            beats += 1
    if rows:
        metrics["beat_count"] = beats
        latest = rows[0]
        quarter = _first_str(latest, ("quarter", "fiscal_quarter", "report_date", "date"))
        if quarter:
            metrics["latest_quarter"] = quarter
        actual = _first_float(latest, ("eps_actual", "actual_eps", "actual"))
        est = _first_float(latest, ("eps_estimate", "estimated_eps", "estimate"))
        surprise = _first_float(latest, ("surprise_pct", "eps_surprise_pct", "surprise_percent"))
        if actual is not None:
            metrics["latest_eps_actual"] = actual
        if est is not None:
            metrics["latest_eps_estimate"] = est
        if surprise is not None:
            metrics["latest_surprise_pct"] = surprise

    summary = f"Retrieved {len(rows)} earnings result(s) ({beats}/{len(rows)} EPS beats)."
    return metrics, summary


def _extract_earnings_calendar_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    events = [item for item in payload if isinstance(item, dict)]
    syms = list(
        dict.fromkeys(
            _first_str(e, ("symbol", "ticker")).upper()
            for e in events
            if _first_str(e, ("symbol", "ticker"))
        )
    )
    metrics: dict[str, Any] = {"event_count": len(events)}
    if syms:
        metrics["symbols"] = syms[:10]
    if events:
        next_date = _first_str(events[0], ("report_date", "earnings_date", "date"))
        if next_date:
            metrics["next_event_date"] = next_date
    next_str = f"; next on {metrics['next_event_date']}" if "next_event_date" in metrics else ""
    return metrics, f"Retrieved {len(events)} earnings calendar event(s){next_str}."


def _extract_quotes_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    quotes = [item for item in payload if isinstance(item, dict)]
    syms = list(
        dict.fromkeys(
            _first_str(q, ("symbol", "ticker")).upper()
            for q in quotes
            if _first_str(q, ("symbol", "ticker"))
        )
    )
    metrics: dict[str, Any] = {"quote_count": len(quotes)}
    if syms:
        metrics["symbols"] = syms[:10]
    if quotes:
        first = quotes[0]
        for metric_name, candidate_keys in (
            ("last_price", ("last_trade_price", "last_price", "price", "mark_price", "close")),
            ("bid_price", ("bid_price", "bid")),
            ("ask_price", ("ask_price", "ask")),
            ("volume", ("volume",)),
            ("change_pct", ("change_pct", "percent_change", "change_percent")),
        ):
            val = _first_float(first, candidate_keys)
            if val is not None:
                metrics[metric_name] = val

    price_info = (
        f" (last={_format_metric_value(metrics['last_price'])})"
        if "last_price" in metrics
        else ""
    )
    return metrics, f"Retrieved {len(quotes)} equity quote(s){price_info}."


def _extract_historicals_metrics(
    payload: list[dict[str, Any]], *, label: str
) -> tuple[dict[str, Any], str]:
    bars = [item for item in payload if isinstance(item, dict)]
    closes = [
        c
        for bar in bars
        if (c := _first_float(bar, ("close_price", "close", "c"))) is not None
    ]
    highs = [
        h
        for bar in bars
        if (h := _first_float(bar, ("high_price", "high", "h"))) is not None
    ]
    lows = [
        lo
        for bar in bars
        if (lo := _first_float(bar, ("low_price", "low", "l"))) is not None
    ]

    metrics: dict[str, Any] = {"bar_count": len(bars)}
    if closes:
        metrics["latest_close"] = round(closes[-1], 4)
        if len(closes) >= 2 and closes[0] > 0:
            ret_pct = ((closes[-1] - closes[0]) / closes[0]) * 100.0
            metrics["period_return_pct"] = round(ret_pct, 2)
    if highs:
        metrics["period_high"] = round(max(highs), 4)
    if lows:
        metrics["period_low"] = round(min(lows), 4)

    ret_note = (
        f", return={metrics['period_return_pct']:+.2f}%"
        if "period_return_pct" in metrics
        else ""
    )
    return metrics, f"Retrieved {len(bars)} {label} historical bar(s){ret_note}."


def _extract_option_chains_metrics(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    contracts: list[dict[str, Any]]
    expirations: list[str] = []

    if isinstance(payload, list):
        contracts = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        raw_exps = payload.get("expiration_dates") or payload.get("expirations")
        if isinstance(raw_exps, list):
            expirations = [str(x) for x in raw_exps if x]
        contracts = []
        for key in ("contracts", "options", "chains", "results", "items"):
            if isinstance(payload.get(key), list):
                contracts = [item for item in payload[key] if isinstance(item, dict)]
                break
    else:
        contracts = []

    if not expirations and contracts:
        expirations = list(
            dict.fromkeys(
                _first_str(c, ("expiration_date", "expiration", "expiry"))
                for c in contracts
                if _first_str(c, ("expiration_date", "expiration", "expiry"))
            )
        )

    metrics: dict[str, Any] = {"contract_count": len(contracts)}
    if expirations:
        metrics["expirations_count"] = len(expirations)
        metrics["sample_expirations"] = expirations[:3]

    ivs = [
        iv
        for c in contracts
        if (iv := _first_float(c, ("implied_volatility", "iv"))) is not None
    ]
    if ivs:
        metrics["avg_implied_volatility"] = round(sum(ivs) / len(ivs), 4)

    ois = [
        oi
        for c in contracts
        if (oi := _first_float(c, ("open_interest", "oi"))) is not None
    ]
    if ois:
        metrics["max_open_interest"] = int(max(ois))

    return (
        metrics,
        f"Retrieved option chain with {len(contracts)} contract(s)"
        + (f" across {len(expirations)} expiration(s)" if expirations else "")
        + ".",
    )


def _extract_scan_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    rows = [item for item in payload if isinstance(item, dict)]
    syms = list(
        dict.fromkeys(
            _first_str(r, ("symbol", "ticker")).upper()
            for r in rows
            if _first_str(r, ("symbol", "ticker"))
        )
    )
    metrics: dict[str, Any] = {"match_count": len(rows)}
    if syms:
        metrics["top_symbols"] = syms[:10]
    top_preview = f" ({', '.join(syms[:5])})" if syms else ""
    return metrics, f"Market scan returned {len(rows)} candidate(s){top_preview}."


def _extract_politician_trades_metrics(payload: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    trades = [item for item in payload if isinstance(item, dict)]
    buys = 0
    sells = 0
    for trade in trades:
        tx_type = _first_str(trade, ("transaction_type", "type", "side", "action")).lower()
        if "buy" in tx_type or "purchase" in tx_type:
            buys += 1
        elif "sell" in tx_type or "sale" in tx_type:
            sells += 1
    metrics: dict[str, Any] = {
        "trade_count": len(trades),
        "buy_count": buys,
        "sell_count": sells,
    }
    if trades:
        latest_date = _first_str(
            trades[0], ("transaction_date", "disclosure_date", "trade_date", "date")
        )
        if latest_date:
            metrics["latest_trade_date"] = latest_date
    return (
        metrics,
        f"Retrieved {len(trades)} disclosed politician trade(s) (buys={buys}, sells={sells}).",
    )


class ResearchToolkit:
    """Desk-oriented deep research orchestrator wrapping Robinhood MCP helpers.

    Every desk method invokes read-only research tools, records a structured
    ``ResearchCitation`` per successful call, and degrades gracefully per tool
    when an endpoint raises ``MCPConnectorError`` or ``MCPTransportError``.
    """

    def __init__(
        self,
        connector: ResearchConnectorProtocol,
        *,
        source: str = DEFAULT_CITATION_SOURCE,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.connector = connector
        self.source = _require_non_empty_str(source, "source")
        self._clock = clock or _utc_now

    def _now_iso(self) -> str:
        return _format_utc_iso(self._clock())

    def _invoke_tool(
        self,
        packet: ResearchPacket,
        *,
        tool: str,
        data_key: str,
        symbol: str,
        fn: Callable[[], Any],
        extractor: Callable[[Any], tuple[dict[str, Any], str]],
    ) -> Any:
        try:
            payload = fn()
        except (MCPConnectorError, MCPTransportError) as exc:
            packet.errors.append(
                {
                    "tool": tool,
                    "symbol": symbol,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
            return None

        packet.data[data_key] = payload
        key_metrics, summary = extractor(payload)
        packet.citations.append(
            ResearchCitation(
                tool=tool,
                symbol=symbol,
                captured_at=self._now_iso(),
                key_metrics=key_metrics,
                summary=summary,
                source=self.source,
            )
        )
        return payload

    # ------------------------------------------------------------------
    # Desk-oriented research packet gatherers
    # ------------------------------------------------------------------

    def gather_fundamental_packet(
        self,
        symbol: str,
        *,
        period: str = "quarterly",
        financials_limit: int = 4,
        filings_limit: int = 10,
        earnings_limit: int = 4,
    ) -> ResearchPacket:
        """Gather fundamental, SEC filing, and earnings evidence for a ticker."""
        sym = _normalize_symbol(symbol)
        packet = ResearchPacket(desk_id="fundamental_balance_sheet", symbol=sym)

        self._invoke_tool(
            packet,
            tool="get_financials",
            data_key="financials",
            symbol=sym,
            fn=lambda: self.connector.get_financials(sym, period=period, limit=financials_limit),
            extractor=_extract_financials_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_equity_fundamentals",
            data_key="fundamentals",
            symbol=sym,
            fn=lambda: self.connector.get_equity_fundamentals(sym),
            extractor=_extract_fundamentals_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_sec_filing_index",
            data_key="sec_filing_index",
            symbol=sym,
            fn=lambda: self.connector.get_sec_filing_index(sym, limit=filings_limit),
            extractor=_extract_sec_index_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_sec_filing_facts",
            data_key="sec_filing_facts",
            symbol=sym,
            fn=lambda: self.connector.get_sec_filing_facts(sym),
            extractor=_extract_sec_facts_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_earnings_results",
            data_key="earnings_results",
            symbol=sym,
            fn=lambda: self.connector.get_earnings_results(sym, limit=earnings_limit),
            extractor=_extract_earnings_results_metrics,
        )
        return packet

    def gather_technical_packet(
        self,
        symbol: str,
        *,
        interval: str = "day",
        span: str = "3month",
        benchmark_index: str = "SPY",
    ) -> ResearchPacket:
        """Gather quotes, equity OHLCV bars, and benchmark index bars."""
        sym = _normalize_symbol(symbol)
        bench = _normalize_symbol(benchmark_index)
        packet = ResearchPacket(desk_id="quant_technicals", symbol=sym)

        self._invoke_tool(
            packet,
            tool="get_equity_quotes",
            data_key="quotes",
            symbol=sym,
            fn=lambda: self.connector.get_equity_quotes([sym]),
            extractor=_extract_quotes_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_equity_historicals",
            data_key="equity_historicals",
            symbol=sym,
            fn=lambda: self.connector.get_equity_historicals(sym, interval=interval, span=span),
            extractor=lambda p: _extract_historicals_metrics(p, label="equity"),
        )
        self._invoke_tool(
            packet,
            tool="get_index_historicals",
            data_key="index_historicals",
            symbol=bench,
            fn=lambda: self.connector.get_index_historicals(bench, interval=interval, span=span),
            extractor=lambda p: _extract_historicals_metrics(p, label="index"),
        )
        return packet

    def gather_options_packet(
        self,
        symbol: str,
        expiration_date: str | None = None,
        *,
        option_type: str | None = None,
    ) -> ResearchPacket:
        """Gather underlying quote and option chain structure for a ticker."""
        sym = _normalize_symbol(symbol)
        packet = ResearchPacket(desk_id="options_structure", symbol=sym)

        self._invoke_tool(
            packet,
            tool="get_equity_quotes",
            data_key="quotes",
            symbol=sym,
            fn=lambda: self.connector.get_equity_quotes([sym]),
            extractor=_extract_quotes_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_option_chains",
            data_key="option_chains",
            symbol=sym,
            fn=lambda: self.connector.get_option_chains(
                sym, expiration_date=expiration_date, option_type=option_type
            ),
            extractor=_extract_option_chains_metrics,
        )
        return packet

    def gather_macro_catalyst_packet(
        self,
        symbols: str | Sequence[str],
        *,
        index_symbol: str = "SPY",
        interval: str = "day",
        span: str = "3month",
        start_date: str | None = None,
        end_date: str | None = None,
        politician_limit: int = 20,
    ) -> ResearchPacket:
        """Gather earnings calendar, index trend, politician disclosures, and quotes."""
        norm_symbols = _normalize_symbols_list(symbols)
        bench = _normalize_symbol(index_symbol)
        symbol_label = ",".join(norm_symbols)
        single_symbol = norm_symbols[0] if len(norm_symbols) == 1 else None
        packet = ResearchPacket(desk_id="macro_catalyst", symbol=symbol_label)

        self._invoke_tool(
            packet,
            tool="get_earnings_calendar",
            data_key="earnings_calendar",
            symbol=symbol_label,
            fn=lambda: self.connector.get_earnings_calendar(
                symbol=single_symbol,
                start_date=start_date,
                end_date=end_date,
            ),
            extractor=_extract_earnings_calendar_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_index_historicals",
            data_key="index_historicals",
            symbol=bench,
            fn=lambda: self.connector.get_index_historicals(bench, interval=interval, span=span),
            extractor=lambda p: _extract_historicals_metrics(p, label="index"),
        )
        self._invoke_tool(
            packet,
            tool="get_politician_trades",
            data_key="politician_trades",
            symbol=symbol_label,
            fn=lambda: self.connector.get_politician_trades(
                symbol=single_symbol,
                limit=politician_limit,
            ),
            extractor=_extract_politician_trades_metrics,
        )
        self._invoke_tool(
            packet,
            tool="get_equity_quotes",
            data_key="quotes",
            symbol=symbol_label,
            fn=lambda: self.connector.get_equity_quotes(norm_symbols),
            extractor=_extract_quotes_metrics,
        )
        return packet

    def run_scanner_packet(
        self,
        criteria: dict[str, Any] | None = None,
        limit: int = 25,
        *,
        desk_id: str = "scanner",
    ) -> ResearchPacket:
        """Run a market scan and wrap candidate matches into a ResearchPacket."""
        packet = ResearchPacket(desk_id=desk_id, symbol="MARKET")
        self._invoke_tool(
            packet,
            tool="run_scan",
            data_key="scan_results",
            symbol="MARKET",
            fn=lambda: self.connector.run_scan(criteria=criteria, limit=limit),
            extractor=_extract_scan_metrics,
        )
        return packet

    def gather_red_team_packet(
        self,
        symbol: str,
        focus: str = "all",
        *,
        interval: str = "day",
        span: str = "3month",
        earnings_limit: int = 4,
        filings_limit: int = 10,
        politician_limit: int = 20,
    ) -> ResearchPacket:
        """Gather independent counter-evidence for the Risk & Red-Team desk."""
        sym = _normalize_symbol(symbol)
        norm_focus = _require_non_empty_str(focus, "focus").lower()
        if norm_focus not in VALID_RED_TEAM_FOCUSES:
            raise ValueError(
                f"Invalid red-team focus {focus!r}; must be one of "
                f"{sorted(VALID_RED_TEAM_FOCUSES)}."
            )

        packet = ResearchPacket(desk_id="risk_red_team", symbol=sym)

        if norm_focus in ("all", "fundamentals"):
            self._invoke_tool(
                packet,
                tool="get_equity_fundamentals",
                data_key="fundamentals",
                symbol=sym,
                fn=lambda: self.connector.get_equity_fundamentals(sym),
                extractor=_extract_fundamentals_metrics,
            )
            self._invoke_tool(
                packet,
                tool="get_earnings_results",
                data_key="earnings_results",
                symbol=sym,
                fn=lambda: self.connector.get_earnings_results(sym, limit=earnings_limit),
                extractor=_extract_earnings_results_metrics,
            )

        if norm_focus in ("all", "technicals"):
            self._invoke_tool(
                packet,
                tool="get_equity_quotes",
                data_key="quotes",
                symbol=sym,
                fn=lambda: self.connector.get_equity_quotes([sym]),
                extractor=_extract_quotes_metrics,
            )
            self._invoke_tool(
                packet,
                tool="get_equity_historicals",
                data_key="equity_historicals",
                symbol=sym,
                fn=lambda: self.connector.get_equity_historicals(sym, interval=interval, span=span),
                extractor=lambda p: _extract_historicals_metrics(p, label="equity"),
            )

        if norm_focus in ("all", "catalysts", "governance"):
            self._invoke_tool(
                packet,
                tool="get_politician_trades",
                data_key="politician_trades",
                symbol=sym,
                fn=lambda: self.connector.get_politician_trades(
                    symbol=sym, limit=politician_limit
                ),
                extractor=_extract_politician_trades_metrics,
            )
            self._invoke_tool(
                packet,
                tool="get_sec_filing_index",
                data_key="sec_filing_index",
                symbol=sym,
                fn=lambda: self.connector.get_sec_filing_index(sym, limit=filings_limit),
                extractor=_extract_sec_index_metrics,
            )

        return packet
