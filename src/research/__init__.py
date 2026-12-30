"""Deep Research Toolkit & Structured Citations for Trading Council v3.

Pure-Python domain module (zero ``neuros`` imports). Wraps the read-only
Robinhood MCP research helpers from ``src.connectors.robinhood_mcp`` via a
structural protocol and emits structured ``ResearchCitation`` and
``ResearchPacket`` artifacts for Investment Committee desks.
"""

from src.research.toolkit import (
    DEFAULT_CITATION_SOURCE,
    VALID_RED_TEAM_FOCUSES,
    ResearchCitation,
    ResearchConnectorProtocol,
    ResearchPacket,
    ResearchToolkit,
)

__all__ = [
    "DEFAULT_CITATION_SOURCE",
    "VALID_RED_TEAM_FOCUSES",
    "ResearchCitation",
    "ResearchConnectorProtocol",
    "ResearchPacket",
    "ResearchToolkit",
]
