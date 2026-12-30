"""Tests for Trading Council v3 Slice 2B: Deep Research Toolkit & Citations."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from src.connectors.robinhood_mcp import (
    MCPConnectorError,
    MCPTransportError,
    RobinhoodMCPConnector,
)
from src.research import (
    DEFAULT_CITATION_SOURCE,
    ResearchCitation,
    ResearchConnectorProtocol,
    ResearchPacket,
    ResearchToolkit,
)


FIXED_DT = datetime(2026, 5, 1, 14, 30, 0, tzinfo=timezone.utc)
FIXED_ISO = "2026-05-01T14:30:00Z"


class FakeResearchConnector:
    """Lightweight in-memory mock conforming to ResearchConnectorProtocol."""

    def __init__(self, fail_tools: dict[str, Exception] | None = None) -> None:
        self.fail_tools: dict[str, Exception] = dict(fail_tools or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _record_and_maybe_fail(self, tool: str, args: dict[str, Any]) -> None:
        self.calls.append((tool, args))
        if tool in self.fail_tools:
            raise self.fail_tools[tool]

    def get_financials(
        self,
        symbol: str,
        period: str = "quarterly",
        limit: int = 4,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_financials", {"symbol": symbol, "period": period, "limit": limit}
        )
        return [
            {
                "fiscal_period": "2026-Q1",
                "revenue": 95_000_000_000.0,
                "net_income": 24_500_000_000.0,
                "eps": 1.62,
                "free_cash_flow": 21_000_000_000.0,
            },
            {
                "fiscal_period": "2025-Q4",
                "revenue": 90_000_000_000.0,
                "net_income": 22_000_000_000.0,
                "eps": 1.48,
            },
        ]

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]:
        self._record_and_maybe_fail("get_equity_fundamentals", {"symbol": symbol})
        return {
            "symbol": symbol,
            "market_cap": 3_100_000_000_000.0,
            "pe_ratio": 29.4,
            "pb_ratio": 42.1,
            "dividend_yield": 0.52,
            "debt_to_equity": 1.45,
            "sector": "Technology",
            "industry": "Consumer Electronics",
        }

    def get_sec_filing_index(
        self,
        symbol: str,
        form_types: str | Sequence[str] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_sec_filing_index",
            {"symbol": symbol, "form_types": form_types, "limit": limit},
        )
        return [
            {"form_type": "10-Q", "filing_date": "2026-04-28", "accession": "0001-26-0001"},
            {"form_type": "8-K", "filing_date": "2026-04-15", "accession": "0001-26-0002"},
        ]

    def get_sec_filing_facts(
        self,
        symbol: str,
        filing_id: str | None = None,
        concept: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_sec_filing_facts",
            {"symbol": symbol, "filing_id": filing_id, "concept": concept},
        )
        return [
            {"concept": "Revenues", "value": 95_000_000_000},
            {"concept": "Assets", "value": 350_000_000_000},
            {"concept": "LongTermDebt", "value": 98_000_000_000},
        ]

    def get_earnings_calendar(
        self,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_earnings_calendar",
            {"symbol": symbol, "start_date": start_date, "end_date": end_date},
        )
        return [
            {"symbol": symbol or "NVDA", "report_date": "2026-05-20", "timing": "after_hours"},
            {"symbol": "MSFT", "report_date": "2026-05-22", "timing": "after_hours"},
        ]

    def get_earnings_results(
        self,
        symbol: str,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_earnings_results", {"symbol": symbol, "limit": limit}
        )
        return [
            {
                "quarter": "2026-Q1",
                "eps_actual": 1.62,
                "eps_estimate": 1.55,
                "surprise_pct": 4.52,
            },
            {
                "quarter": "2025-Q4",
                "eps_actual": 1.48,
                "eps_estimate": 1.50,
                "surprise_pct": -1.33,
            },
        ]

    def get_equity_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_equity_historicals",
            {"symbol": symbol, "interval": interval, "span": span},
        )
        return [
            {"close_price": 100.0, "high_price": 102.0, "low_price": 98.5},
            {"close_price": 105.0, "high_price": 107.0, "low_price": 101.0},
            {"close_price": 112.0, "high_price": 114.5, "low_price": 104.0},
        ]

    def get_index_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_index_historicals",
            {"symbol": symbol, "interval": interval, "span": span},
        )
        return [
            {"close_price": 500.0, "high_price": 505.0, "low_price": 495.0},
            {"close_price": 525.0, "high_price": 530.0, "low_price": 510.0},
        ]

    def get_equity_quotes(self, symbols: str | Sequence[str]) -> list[dict[str, Any]]:
        self._record_and_maybe_fail("get_equity_quotes", {"symbols": list(symbols) if not isinstance(symbols, str) else [symbols]})
        sym_list = [symbols] if isinstance(symbols, str) else list(symbols)
        return [
            {
                "symbol": sym,
                "last_trade_price": 185.25,
                "bid_price": 185.20,
                "ask_price": 185.30,
                "volume": 42_500_000,
                "change_pct": 1.42,
            }
            for sym in sym_list
        ]

    def get_option_chains(
        self,
        symbol: str,
        expiration_date: str | None = None,
        option_type: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_option_chains",
            {
                "symbol": symbol,
                "expiration_date": expiration_date,
                "option_type": option_type,
            },
        )
        return {
            "symbol": symbol,
            "expiration_dates": [expiration_date or "2026-06-19", "2026-07-17"],
            "contracts": [
                {
                    "strike": 190.0,
                    "type": "call",
                    "expiration_date": expiration_date or "2026-06-19",
                    "implied_volatility": 0.32,
                    "open_interest": 1450,
                },
                {
                    "strike": 180.0,
                    "type": "put",
                    "expiration_date": expiration_date or "2026-06-19",
                    "implied_volatility": 0.36,
                    "open_interest": 980,
                },
            ],
        }

    def run_scan(
        self,
        criteria: dict[str, Any] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "run_scan", {"criteria": criteria, "limit": limit}
        )
        return [
            {"symbol": "NVDA", "score": 94.2},
            {"symbol": "AVGO", "score": 89.5},
            {"symbol": "AMD", "score": 84.1},
        ]

    def get_politician_trades(
        self,
        symbol: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        self._record_and_maybe_fail(
            "get_politician_trades", {"symbol": symbol, "limit": limit}
        )
        return [
            {
                "symbol": symbol or "NVDA",
                "transaction_type": "purchase",
                "transaction_date": "2026-04-20",
            },
            {
                "symbol": symbol or "NVDA",
                "transaction_type": "sale",
                "transaction_date": "2026-04-10",
            },
        ]


def _make_toolkit(fail_tools: dict[str, Exception] | None = None) -> tuple[ResearchToolkit, FakeResearchConnector]:
    connector = FakeResearchConnector(fail_tools=fail_tools)
    toolkit = ResearchToolkit(connector, clock=lambda: FIXED_DT)
    return toolkit, connector


def test_protocol_conformance() -> None:
    fake = FakeResearchConnector()
    assert isinstance(fake, ResearchConnectorProtocol)

    class _DummyTransport:
        def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
            return {}

    real_connector = RobinhoodMCPConnector(transport=_DummyTransport())
    assert isinstance(real_connector, ResearchConnectorProtocol)


def test_research_citation_round_trip_and_defaults() -> None:
    citation = ResearchCitation(
        tool="get_equity_fundamentals",
        symbol="aapl",
        captured_at=FIXED_ISO,
        key_metrics={"pe_ratio": 29.4, "sector": "Technology"},
        summary="  Retrieved equity fundamentals. ",
    )
    assert citation.symbol == "AAPL"
    assert citation.source == DEFAULT_CITATION_SOURCE
    assert citation.summary == "Retrieved equity fundamentals."

    as_dict = citation.to_dict()
    assert as_dict == {
        "tool": "get_equity_fundamentals",
        "symbol": "AAPL",
        "captured_at": FIXED_ISO,
        "key_metrics": {"pe_ratio": 29.4, "sector": "Technology"},
        "summary": "Retrieved equity fundamentals.",
        "source": "robinhood_mcp",
    }

    restored = ResearchCitation.from_dict(as_dict)
    assert restored == citation

    # Ensure JSON serializability
    decoded = json.loads(json.dumps(as_dict))
    assert ResearchCitation.from_dict(decoded) == citation


def test_gather_fundamental_packet_captures_all_citations() -> None:
    toolkit, connector = _make_toolkit()
    packet = toolkit.gather_fundamental_packet("aapl")

    assert packet.desk_id == "fundamental_balance_sheet"
    assert packet.symbol == "AAPL"
    assert packet.errors == []
    assert [c.tool for c in packet.citations] == [
        "get_financials",
        "get_equity_fundamentals",
        "get_sec_filing_index",
        "get_sec_filing_facts",
        "get_earnings_results",
    ]
    assert all(c.symbol == "AAPL" for c in packet.citations)
    assert all(c.captured_at == FIXED_ISO for c in packet.citations)
    assert all(c.source == "robinhood_mcp" for c in packet.citations)

    by_tool = {c.tool: c for c in packet.citations}
    assert by_tool["get_financials"].key_metrics["statement_count"] == 2
    assert by_tool["get_financials"].key_metrics["revenue"] == 95_000_000_000.0
    assert by_tool["get_equity_fundamentals"].key_metrics["pe_ratio"] == 29.4
    assert by_tool["get_sec_filing_index"].key_metrics["filing_count"] == 2
    assert by_tool["get_sec_filing_index"].key_metrics["latest_form"] == "10-Q"
    assert by_tool["get_sec_filing_facts"].key_metrics["fact_count"] == 3
    assert by_tool["get_earnings_results"].key_metrics["beat_count"] == 1
    assert set(packet.data.keys()) == {
        "financials",
        "fundamentals",
        "sec_filing_index",
        "sec_filing_facts",
        "earnings_results",
    }
    assert len(connector.calls) == 5


def test_gather_technical_packet_captures_quotes_and_historicals() -> None:
    toolkit, _ = _make_toolkit()
    packet = toolkit.gather_technical_packet("nvda", benchmark_index="qqq")

    assert packet.desk_id == "quant_technicals"
    assert packet.symbol == "NVDA"
    assert packet.errors == []
    assert [c.tool for c in packet.citations] == [
        "get_equity_quotes",
        "get_equity_historicals",
        "get_index_historicals",
    ]
    by_tool = {c.tool: c for c in packet.citations}
    assert by_tool["get_equity_quotes"].key_metrics["last_price"] == 185.25
    assert by_tool["get_equity_historicals"].key_metrics["bar_count"] == 3
    assert by_tool["get_equity_historicals"].key_metrics["period_return_pct"] == 12.0
    assert by_tool["get_index_historicals"].symbol == "QQQ"
    assert by_tool["get_index_historicals"].key_metrics["period_return_pct"] == 5.0


def test_gather_options_packet_passes_expiration_and_extracts_metrics() -> None:
    toolkit, connector = _make_toolkit()
    packet = toolkit.gather_options_packet("msft", expiration_date="2026-06-19")

    assert packet.desk_id == "options_structure"
    assert packet.symbol == "MSFT"
    assert packet.errors == []
    assert [c.tool for c in packet.citations] == [
        "get_equity_quotes",
        "get_option_chains",
    ]
    chain_citation = packet.citations[1]
    assert chain_citation.key_metrics["contract_count"] == 2
    assert chain_citation.key_metrics["max_open_interest"] == 1450
    assert chain_citation.key_metrics["avg_implied_volatility"] == 0.34
    assert connector.calls[1] == (
        "get_option_chains",
        {"symbol": "MSFT", "expiration_date": "2026-06-19", "option_type": None},
    )


def test_gather_macro_catalyst_packet_multi_and_single_symbol() -> None:
    toolkit, connector = _make_toolkit()
    packet = toolkit.gather_macro_catalyst_packet(["spy", "qqq", "spy"])

    assert packet.desk_id == "macro_catalyst"
    assert packet.symbol == "SPY,QQQ"
    assert packet.errors == []
    assert [c.tool for c in packet.citations] == [
        "get_earnings_calendar",
        "get_index_historicals",
        "get_politician_trades",
        "get_equity_quotes",
    ]
    # Multi-symbol passes symbol=None to calendar/politician endpoints and list to quotes
    calls_by_tool = dict(connector.calls)
    assert calls_by_tool["get_earnings_calendar"]["symbol"] is None
    assert calls_by_tool["get_politician_trades"]["symbol"] is None
    assert calls_by_tool["get_equity_quotes"]["symbols"] == ["SPY", "QQQ"]

    by_tool = {c.tool: c for c in packet.citations}
    assert by_tool["get_earnings_calendar"].key_metrics["event_count"] == 2
    assert by_tool["get_politician_trades"].key_metrics["buy_count"] == 1
    assert by_tool["get_politician_trades"].key_metrics["sell_count"] == 1

    # Single symbol passes explicit ticker filter
    single_toolkit, single_conn = _make_toolkit()
    single_pkt = single_toolkit.gather_macro_catalyst_packet("nvda")
    assert single_pkt.symbol == "NVDA"
    single_calls = dict(single_conn.calls)
    assert single_calls["get_earnings_calendar"]["symbol"] == "NVDA"
    assert single_calls["get_politician_trades"]["symbol"] == "NVDA"


def test_run_scanner_packet() -> None:
    toolkit, connector = _make_toolkit()
    packet = toolkit.run_scanner_packet(criteria={"min_volume": 1_000_000}, limit=10)

    assert packet.desk_id == "scanner"
    assert packet.symbol == "MARKET"
    assert packet.errors == []
    assert len(packet.citations) == 1
    citation = packet.citations[0]
    assert citation.tool == "run_scan"
    assert citation.symbol == "MARKET"
    assert citation.key_metrics["match_count"] == 3
    assert citation.key_metrics["top_symbols"] == ["NVDA", "AVGO", "AMD"]
    assert connector.calls == [
        ("run_scan", {"criteria": {"min_volume": 1_000_000}, "limit": 10})
    ]


def test_gather_red_team_packet_all_and_focused() -> None:
    toolkit, _ = _make_toolkit()
    full_pkt = toolkit.gather_red_team_packet("tsla", focus="all")
    assert full_pkt.desk_id == "risk_red_team"
    assert full_pkt.symbol == "TSLA"
    assert full_pkt.errors == []
    assert [c.tool for c in full_pkt.citations] == [
        "get_equity_fundamentals",
        "get_earnings_results",
        "get_equity_quotes",
        "get_equity_historicals",
        "get_politician_trades",
        "get_sec_filing_index",
    ]

    tech_pkt = toolkit.gather_red_team_packet("tsla", focus="technicals")
    assert [c.tool for c in tech_pkt.citations] == [
        "get_equity_quotes",
        "get_equity_historicals",
    ]

    gov_pkt = toolkit.gather_red_team_packet("tsla", focus="governance")
    assert [c.tool for c in gov_pkt.citations] == [
        "get_politician_trades",
        "get_sec_filing_index",
    ]

    with pytest.raises(ValueError, match="Invalid red-team focus"):
        toolkit.gather_red_team_packet("tsla", focus="unknown_mode")


def test_partial_failure_degrades_gracefully_per_tool() -> None:
    toolkit, _ = _make_toolkit(
        fail_tools={
            "get_sec_filing_index": MCPTransportError("HTTP 503 upstream timeout"),
            "get_earnings_results": MCPConnectorError("Malformed earnings schema"),
        }
    )
    packet = toolkit.gather_fundamental_packet("AAPL")

    # 3 of 5 tools still succeed and produce citations
    assert [c.tool for c in packet.citations] == [
        "get_financials",
        "get_equity_fundamentals",
        "get_sec_filing_facts",
    ]
    assert set(packet.data.keys()) == {
        "financials",
        "fundamentals",
        "sec_filing_facts",
    }
    assert len(packet.errors) == 2
    assert packet.errors[0] == {
        "tool": "get_sec_filing_index",
        "symbol": "AAPL",
        "error_type": "MCPTransportError",
        "error": "HTTP 503 upstream timeout",
    }
    assert packet.errors[1] == {
        "tool": "get_earnings_results",
        "symbol": "AAPL",
        "error_type": "MCPConnectorError",
        "error": "Malformed earnings schema",
    }

    prompt = packet.format_for_prompt()
    assert "## Research Packet [fundamental_balance_sheet] — AAPL" in prompt
    assert "Citations captured: 3 | Tool errors: 2" in prompt
    assert "[get_financials]" in prompt
    assert "### Unavailable / Failed Tools" in prompt
    assert "get_sec_filing_index (AAPL): HTTP 503 upstream timeout" in prompt
    assert "get_earnings_results (AAPL): Malformed earnings schema" in prompt


def test_packet_serialization_round_trip_and_prompt_truncation() -> None:
    toolkit, _ = _make_toolkit(
        fail_tools={"get_index_historicals": MCPTransportError("Rate limited")}
    )
    packet = toolkit.gather_technical_packet("NVDA")

    serialized = packet.to_dict()
    json_blob = json.dumps(serialized)
    restored = ResearchPacket.from_dict(json.loads(json_blob))

    assert restored.desk_id == packet.desk_id
    assert restored.symbol == packet.symbol
    assert restored.citations == packet.citations
    assert restored.data == packet.data
    assert restored.errors == packet.errors

    full_prompt = restored.format_for_prompt()
    assert "[get_equity_quotes]" in full_prompt
    assert "[get_equity_historicals]" in full_prompt
    assert "Rate limited" in full_prompt

    truncated = restored.format_for_prompt(max_chars=120)
    assert len(truncated) <= 120
    assert truncated.endswith("... [truncated]")

    with pytest.raises(ValueError, match="max_chars"):
        restored.format_for_prompt(max_chars=0)


def test_end_to_end_with_robinhood_mcp_connector_mock_transport() -> None:
    """Verify ResearchToolkit works seamlessly with a real RobinhoodMCPConnector."""

    class _MockTransport:
        def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
            if tool_name == "get_equity_quotes":
                return {"quotes": [{"symbol": "AAPL", "last_trade_price": 210.5}]}
            if tool_name == "get_option_chains":
                raise MCPTransportError("options endpoint unavailable")
            raise AssertionError(f"Unexpected tool: {tool_name}")

    connector = RobinhoodMCPConnector(transport=_MockTransport())
    toolkit = ResearchToolkit(connector, clock=lambda: FIXED_DT)
    packet = toolkit.gather_options_packet("aapl")

    assert packet.symbol == "AAPL"
    assert len(packet.citations) == 1
    assert packet.citations[0].tool == "get_equity_quotes"
    assert packet.citations[0].key_metrics["last_price"] == 210.5
    assert len(packet.errors) == 1
    assert packet.errors[0]["tool"] == "get_option_chains"
    assert "options endpoint unavailable" in packet.errors[0]["error"]


def test_zero_neuros_imports_in_research_package() -> None:
    research_dir = Path(__file__).resolve().parents[1] / "src" / "research"
    for py_file in sorted(research_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), f"Forbidden neuros import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("neuros"), f"Forbidden neuros import in {py_file}"
