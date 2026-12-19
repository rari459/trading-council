"""Pure-Python domain package for the Trading Council core engine.

Provides deterministic policy enforcement, ledger reconciliation,
OPS v1 checkpoint validation, and strategy scoring with zero external dependencies.
"""

from src.policy import (
    AccountState,
    InstrumentType,
    KillSwitchLevel,
    OrderIntent,
    PolicyDecision,
    PolicyEngine,
    PolicyViolation,
    Sleeve,
    WashSaleRecord,
)
from src.reconciler import (
    Discrepancy,
    OpsCheckpoint,
    OpsValidationResult,
    ReconciliationReport,
    Reconciler,
    validate_ops_checkpoint,
)
from src.scorer import (
    PromotionDecision,
    StrategyScore,
    StrategyScorer,
)

__all__ = [
    "AccountState",
    "Discrepancy",
    "InstrumentType",
    "KillSwitchLevel",
    "OpsCheckpoint",
    "OpsValidationResult",
    "OrderIntent",
    "PolicyDecision",
    "PolicyEngine",
    "PolicyViolation",
    "PromotionDecision",
    "Reconciler",
    "ReconciliationReport",
    "Sleeve",
    "StrategyScore",
    "StrategyScorer",
    "WashSaleRecord",
    "validate_ops_checkpoint",
]
