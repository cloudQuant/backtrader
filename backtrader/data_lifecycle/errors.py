"""Exception hierarchy for dynamic Data lifecycle management (Iteration 52)."""

from __future__ import annotations


class DynamicDataLifecycleError(RuntimeError):
    """Base runtime error for dynamic Data lifecycle operations."""


class DynamicModeConfigurationError(ValueError):
    """Raised when Cerebro configuration violates the dynamic/archive capability matrix."""


class MissingMasterClockError(DynamicModeConfigurationError):
    """Raised when no fixed master-clock Data feed is registered in Cerebro.datas."""


class UnknownInstrumentError(KeyError):
    """Raised when an instrument_id does not exist or has known_at > current simulation time."""

    def __init__(self, instrument_id: str) -> None:
        self.instrument_id = instrument_id
        super().__init__(f"Unknown or unannounced instrument_id: {instrument_id!r}")


class InactiveInstrumentError(DynamicDataLifecycleError):
    """Raised by require_active_data() when an announced instrument is not ACTIVE."""

    def __init__(self, instrument_id: str, status: str) -> None:
        self.instrument_id = instrument_id
        self.status = status
        super().__init__(f"Instrument {instrument_id!r} is not ACTIVE (current status={status})")


class ArchivedDataAccessError(RuntimeError):
    """Raised when line data or prices are read from an ARCHIVED Data shell."""


class FixedWindowBudgetExceededError(DynamicDataLifecycleError):
    """Raised when a dynamic scope's cross-source fixed lookback exceeds fixed_window_budget."""


class PendingDrainLimitExceededError(DynamicDataLifecycleError):
    """Raised when concurrent DRAINING instruments exceed RetirementPolicy.max_pending_drain."""


class CrossDynamicDependencyError(DynamicModeConfigurationError):
    """Raised when a dynamic indicator scope references another dynamic Data feed."""


class UnsupportedAnalyzerError(DynamicModeConfigurationError):
    """Raised when a fixed-datas wide-table Analyzer or unadapted Observer is attached."""


class SettlementError(DynamicDataLifecycleError):
    """Raised on missing/non-finite settlement prices, term conflicts, or unsettled open legs."""


class MasterClockCoverageError(DynamicDataLifecycleError):
    """Raised when the fixed master clock hits EOF while dynamic bars or settlements remain."""


class DataSourceCorruptionError(DynamicDataLifecycleError):
    """Raised on misaligned shard byte offsets, malformed bars, or non-monotonic timestamps."""


class CrossTradeIdConflictError(DynamicDataLifecycleError):
    """Raised when an order violates the single-active-tradeid per position leg invariant."""
