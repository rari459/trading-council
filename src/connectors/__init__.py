"""External brokerage and data connectors for the Trading Council.

All connectors are fail-closed, domain-isolated (zero ``neuros`` imports),
and disable live writes by default.
"""

from src.connectors.portfolio_sync import (
    build_account_state_from_snapshot,
    load_portfolio_snapshot,
    proposal_to_order_params,
)
from src.connectors.robinhood_mcp import (
    DEFAULT_ROBINHOOD_MCP_URL,
    ExecutionResult,
    JsonRpcMCPTransport,
    MCPConnectorError,
    MCPTransport,
    MCPTransportError,
    RobinhoodMCPConnector,
)

__all__ = [
    "DEFAULT_ROBINHOOD_MCP_URL",
    "ExecutionResult",
    "JsonRpcMCPTransport",
    "MCPConnectorError",
    "MCPTransport",
    "MCPTransportError",
    "RobinhoodMCPConnector",
    "build_account_state_from_snapshot",
    "load_portfolio_snapshot",
    "proposal_to_order_params",
]
