"""Unit tests for RobinhoodMCPConnector read-only research helpers (v3 Slice 2A).

100% mocked MCPTransport — ZERO live network or brokerage calls.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.connectors import (
    MCPConnectorError,
    MCPTransport,
    MCPTransportError,
    RobinhoodMCPConnector,
)


class MockMCPTransport:
    """In-memory mock MCPTransport recording every call in order."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses: dict[str, Any] = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        args = dict(arguments or {})
        self.calls.append((tool_name, args))
        handler = self.responses.get(tool_name)
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(args)
        return handler


# ---------------------------------------------------------------------------
# Happy-path tests for all 12 read-only research helpers
# ---------------------------------------------------------------------------


class TestReadOnlyResearchHelpers:
    def test_get_financials_default_and_wrapped_list(self) -> None:
        transport = MockMCPTransport(
            {
                "get_financials": {
                    "financials": [
                        {"period": "2026Q3", "revenue": 35100000000},
                        {"period": "2026Q2", "revenue": 30040000000},
                    ]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        assert isinstance(transport, MCPTransport)

        res = conn.get_financials("  nvda ", period="QUARTERLY", limit=2)
        assert res == [
            {"period": "2026Q3", "revenue": 35100000000},
            {"period": "2026Q2", "revenue": 30040000000},
        ]
        assert transport.calls == [
            ("get_financials", {"symbol": "NVDA", "period": "quarterly", "limit": 2})
        ]

    def test_get_financials_structured_dict_payload(self) -> None:
        transport = MockMCPTransport(
            {
                "get_financials": {
                    "data": {
                        "symbol": "NVDA",
                        "income_statement": [{"revenue": 35100000000}],
                        "balance_sheet": [{"cash": 38500000000}],
                    }
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        res = conn.get_financials("nvda")
        assert res == {
            "symbol": "NVDA",
            "income_statement": [{"revenue": 35100000000}],
            "balance_sheet": [{"cash": 38500000000}],
        }
        assert transport.calls == [
            ("get_financials", {"symbol": "NVDA", "period": "quarterly", "limit": 4})
        ]

    def test_get_equity_fundamentals_unwraps_nested_dict(self) -> None:
        transport = MockMCPTransport(
            {
                "get_equity_fundamentals": {
                    "data": {
                        "fundamentals": {
                            "symbol": "NVO",
                            "pe_ratio": 24.5,
                            "market_cap": 310000000000,
                        }
                    }
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)
        res = conn.get_equity_fundamentals(" nvo ")
        assert res == {"symbol": "NVO", "pe_ratio": 24.5, "market_cap": 310000000000}
        assert transport.calls == [("get_equity_fundamentals", {"symbol": "NVO"})]

    def test_get_sec_filing_index_omits_none_and_normalizes_form_types(self) -> None:
        transport = MockMCPTransport(
            {
                "get_sec_filing_index": {
                    "filings": [
                        {"filing_id": "0001-26-0001", "form_type": "10-K"},
                        {"filing_id": "0001-26-0002", "form_type": "10-Q"},
                    ]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_default = conn.get_sec_filing_index("aapl")
        assert len(res_default) == 2
        assert transport.calls[-1] == ("get_sec_filing_index", {"symbol": "AAPL", "limit": 10})

        res_filtered = conn.get_sec_filing_index(
            "aapl", form_types=["10-k", " 10-q ", "10-K"], limit=5
        )
        assert len(res_filtered) == 2
        assert transport.calls[-1] == (
            "get_sec_filing_index",
            {"symbol": "AAPL", "limit": 5, "form_types": ["10-K", "10-Q"]},
        )

        # Single string form_types accepted
        conn.get_sec_filing_index("aapl", form_types="8-k", limit=3)
        assert transport.calls[-1] == (
            "get_sec_filing_index",
            {"symbol": "AAPL", "limit": 3, "form_types": ["8-K"]},
        )

    def test_get_sec_filing_facts_optional_params_omitted_when_none(self) -> None:
        transport = MockMCPTransport(
            {
                "get_sec_filing_facts": {
                    "facts": [{"concept": "Revenues", "value": 94930000000, "unit": "USD"}]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res1 = conn.get_sec_filing_facts("msft")
        assert res1 == [{"concept": "Revenues", "value": 94930000000, "unit": "USD"}]
        assert transport.calls[-1] == ("get_sec_filing_facts", {"symbol": "MSFT"})

        conn.get_sec_filing_facts("msft", filing_id="  acc-123 ", concept=" Revenues ")
        assert transport.calls[-1] == (
            "get_sec_filing_facts",
            {"symbol": "MSFT", "filing_id": "acc-123", "concept": "Revenues"},
        )

    def test_get_earnings_calendar_all_optional_params(self) -> None:
        transport = MockMCPTransport(
            {
                "get_earnings_calendar": {
                    "events": [{"symbol": "NVDA", "report_date": "2027-02-24"}]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_all = conn.get_earnings_calendar()
        assert res_all == [{"symbol": "NVDA", "report_date": "2027-02-24"}]
        assert transport.calls[-1] == ("get_earnings_calendar", {})

        conn.get_earnings_calendar(
            symbol="nvda", start_date="2027-01-01", end_date="2027-03-31"
        )
        assert transport.calls[-1] == (
            "get_earnings_calendar",
            {"symbol": "NVDA", "start_date": "2027-01-01", "end_date": "2027-03-31"},
        )

    def test_get_earnings_results(self) -> None:
        transport = MockMCPTransport(
            {
                "get_earnings_results": {
                    "earnings": [{"quarter": "2026Q3", "eps_actual": 0.81, "eps_est": 0.75}]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res = conn.get_earnings_results("amd", limit=6)
        assert res == [{"quarter": "2026Q3", "eps_actual": 0.81, "eps_est": 0.75}]
        assert transport.calls == [("get_earnings_results", {"symbol": "AMD", "limit": 6})]

    def test_get_equity_historicals(self) -> None:
        transport = MockMCPTransport(
            {
                "get_equity_historicals": {
                    "bars": [{"begins_at": "2026-12-29", "close": 140.25}]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res = conn.get_equity_historicals("nvda", interval="WEEK", span="YEAR")
        assert res == [{"begins_at": "2026-12-29", "close": 140.25}]
        assert transport.calls == [
            (
                "get_equity_historicals",
                {"symbol": "NVDA", "interval": "week", "span": "year"},
            )
        ]

    def test_get_index_historicals(self) -> None:
        transport = MockMCPTransport(
            {
                "get_index_historicals": [
                    {"begins_at": "2026-12-29", "close": 5980.5},
                ]
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res = conn.get_index_historicals("spx")
        assert res == [{"begins_at": "2026-12-29", "close": 5980.5}]
        assert transport.calls == [
            (
                "get_index_historicals",
                {"symbol": "SPX", "interval": "day", "span": "3month"},
            )
        ]

    def test_get_equity_quotes_single_str_and_list_normalization(self) -> None:
        transport = MockMCPTransport(
            {
                "get_equity_quotes": {
                    "quotes": [
                        {"symbol": "NVDA", "last_trade_price": 140.25},
                        {"symbol": "AMD", "last_trade_price": 128.10},
                    ]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_list = conn.get_equity_quotes([" nvda ", "amd", "NVDA"])
        assert len(res_list) == 2
        assert transport.calls[-1] == ("get_equity_quotes", {"symbols": ["NVDA", "AMD"]})

        # Single string input + single-quote dict response
        single_transport = MockMCPTransport(
            {"get_equity_quotes": {"symbol": "NVO", "last_trade_price": 41.20}}
        )
        single_conn = RobinhoodMCPConnector(transport=single_transport)
        res_single = single_conn.get_equity_quotes(" nvo ")
        assert res_single == [{"symbol": "NVO", "last_trade_price": 41.20}]
        assert single_transport.calls == [("get_equity_quotes", {"symbols": ["NVO"]})]

    def test_get_option_chains_optional_filters(self) -> None:
        transport = MockMCPTransport(
            {
                "get_option_chains": {
                    "symbol": "NVDA",
                    "expirations": ["2027-02-19"],
                    "contracts": [{"strike": 150.0, "type": "call", "open_interest": 820}],
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_base = conn.get_option_chains("nvda")
        assert isinstance(res_base, dict)
        assert res_base["symbol"] == "NVDA"
        assert transport.calls[-1] == ("get_option_chains", {"symbol": "NVDA"})

        conn.get_option_chains("nvda", expiration_date="2027-02-19", option_type="CALL")
        assert transport.calls[-1] == (
            "get_option_chains",
            {
                "symbol": "NVDA",
                "expiration_date": "2027-02-19",
                "option_type": "call",
            },
        )

    def test_run_scan_default_and_with_criteria(self) -> None:
        transport = MockMCPTransport(
            {
                "run_scan": {
                    "matches": [{"symbol": "NVDA", "rs_rank": 96}]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_default = conn.run_scan()
        assert res_default == [{"symbol": "NVDA", "rs_rank": 96}]
        assert transport.calls[-1] == ("run_scan", {"limit": 25})

        criteria = {"min_volume": 1000000, "sector": "Technology"}
        conn.run_scan(criteria=criteria, limit=10)
        assert transport.calls[-1] == (
            "run_scan",
            {"limit": 10, "criteria": {"min_volume": 1000000, "sector": "Technology"}},
        )

    def test_get_politician_trades_optional_symbol(self) -> None:
        transport = MockMCPTransport(
            {
                "get_politician_trades": {
                    "trades": [
                        {"symbol": "NVDA", "politician": "Rep. Example", "type": "purchase"}
                    ]
                }
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        res_all = conn.get_politician_trades()
        assert res_all == [
            {"symbol": "NVDA", "politician": "Rep. Example", "type": "purchase"}
        ]
        assert transport.calls[-1] == ("get_politician_trades", {"limit": 20})

        conn.get_politician_trades(symbol="nvda", limit=5)
        assert transport.calls[-1] == (
            "get_politician_trades",
            {"limit": 5, "symbol": "NVDA"},
        )


# ---------------------------------------------------------------------------
# Input validation (zero transport calls on invalid arguments)
# ---------------------------------------------------------------------------


class TestInputValidation:
    @pytest.mark.parametrize("bad_symbol", ["", "   ", None, 123])
    def test_required_symbol_validation_blocks_transport(self, bad_symbol: Any) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(ValueError, match="symbol"):
            conn.get_financials(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_equity_fundamentals(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_sec_filing_index(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_sec_filing_facts(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_earnings_results(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_equity_historicals(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_index_historicals(bad_symbol)
        with pytest.raises(ValueError, match="symbol"):
            conn.get_option_chains(bad_symbol)

        assert transport.calls == []

    @pytest.mark.parametrize("bad_limit", [0, -1, True, False, 1.5, "4"])
    def test_positive_limit_validation_blocks_transport(self, bad_limit: Any) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(ValueError, match="limit"):
            conn.get_financials("NVDA", limit=bad_limit)
        with pytest.raises(ValueError, match="limit"):
            conn.get_sec_filing_index("NVDA", limit=bad_limit)
        with pytest.raises(ValueError, match="limit"):
            conn.get_earnings_results("NVDA", limit=bad_limit)
        with pytest.raises(ValueError, match="limit"):
            conn.run_scan(limit=bad_limit)
        with pytest.raises(ValueError, match="limit"):
            conn.get_politician_trades(limit=bad_limit)

        assert transport.calls == []

    @pytest.mark.parametrize("bad_symbols", ["", "   ", [], ["NVDA", ""], None, 42])
    def test_get_equity_quotes_symbols_validation(self, bad_symbols: Any) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(ValueError, match="symbols"):
            conn.get_equity_quotes(bad_symbols)

        assert transport.calls == []

    def test_optional_and_enum_parameter_validation(self) -> None:
        transport = MockMCPTransport()
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(ValueError, match="option_type"):
            conn.get_option_chains("NVDA", option_type="straddle")
        with pytest.raises(ValueError, match="criteria"):
            conn.run_scan(criteria=["not-a-dict"])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="form_types"):
            conn.get_sec_filing_index("NVDA", form_types=[])
        with pytest.raises(ValueError, match="symbol"):
            conn.get_earnings_calendar(symbol="   ")
        with pytest.raises(ValueError, match="symbol"):
            conn.get_politician_trades(symbol="   ")
        with pytest.raises(ValueError, match="period"):
            conn.get_financials("NVDA", period="")
        with pytest.raises(ValueError, match="interval"):
            conn.get_equity_historicals("NVDA", interval="")
        with pytest.raises(ValueError, match="span"):
            conn.get_index_historicals("SPX", span="  ")

        assert transport.calls == []


# ---------------------------------------------------------------------------
# Transport error propagation & malformed payload handling
# ---------------------------------------------------------------------------


class TestErrorPropagation:
    def test_mcp_transport_error_propagates_verbatim(self) -> None:
        err = MCPTransportError("rate limited by Robinhood MCP")
        transport = MockMCPTransport({"get_equity_fundamentals": err})
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(MCPTransportError, match="rate limited"):
            conn.get_equity_fundamentals("NVDA")

    def test_mcp_connector_error_propagates_verbatim(self) -> None:
        err = MCPConnectorError("upstream schema contract mismatch")
        transport = MockMCPTransport({"get_financials": err})
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(MCPConnectorError, match="schema contract mismatch") as exc_info:
            conn.get_financials("NVDA")
        assert type(exc_info.value) is MCPConnectorError

    def test_unexpected_exception_wrapped_in_mcp_transport_error(self) -> None:
        transport = MockMCPTransport({"run_scan": RuntimeError("socket closed")})
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(MCPTransportError, match="socket closed"):
            conn.run_scan()

    def test_malformed_payloads_raise_mcp_transport_error(self) -> None:
        transport = MockMCPTransport(
            {
                "get_equity_fundamentals": ["not", "a", "dict"],
                "get_sec_filing_index": {"unexpected": 123},
                "get_earnings_results": ["not-a-dict-entry"],
                "get_financials": "raw-string",
            }
        )
        conn = RobinhoodMCPConnector(transport=transport)

        with pytest.raises(MCPTransportError, match="Expected dict"):
            conn.get_equity_fundamentals("NVDA")
        with pytest.raises(MCPTransportError, match="Expected list or dict"):
            conn.get_sec_filing_index("NVDA")
        with pytest.raises(MCPTransportError, match="Malformed entry"):
            conn.get_earnings_results("NVDA")
        with pytest.raises(MCPTransportError, match="Expected dict or list"):
            conn.get_financials("NVDA")
