"""Fail-closed auto-execution pipeline for Trading Council v3.

Pure-Python domain package (zero ``neuros`` imports).
"""

from src.execution.auto_executor import (
    LIVE_EXECUTION_ENV_VAR,
    AutoExecutionOutcome,
    AutoExecutionPipeline,
    is_live_execution_enabled,
    memo_to_order_intent,
    memo_to_order_params,
)

__all__ = [
    "AutoExecutionOutcome",
    "AutoExecutionPipeline",
    "LIVE_EXECUTION_ENV_VAR",
    "is_live_execution_enabled",
    "memo_to_order_intent",
    "memo_to_order_params",
]
