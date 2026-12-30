"""Dynamic Hedge Fund Desk Registry & Provider Pool Router (Trading Council v3).

Pure-Python domain package (zero ``neuros`` imports) decoupling logical
investment-committee desks from physical AI CLI providers.
"""

from src.desks.registry import (
    CORE_DESK_IDS,
    SPECIALIST_DESK_IDS,
    DeskRegistry,
    DeskSpec,
    build_default_desks,
)
from src.desks.router import (
    DeskRunRecord,
    ProviderHealth,
    ProviderPoolRouter,
    build_isolated_desk_prompt,
    classify_failure,
)

__all__ = [
    "CORE_DESK_IDS",
    "SPECIALIST_DESK_IDS",
    "DeskRegistry",
    "DeskSpec",
    "DeskRunRecord",
    "ProviderHealth",
    "ProviderPoolRouter",
    "build_default_desks",
    "build_isolated_desk_prompt",
    "classify_failure",
]
