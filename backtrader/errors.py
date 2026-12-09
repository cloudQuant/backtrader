#!/usr/bin/env python
"""Exception Classes Module - Custom exceptions for backtrader.

This module defines the exception hierarchy used throughout the
backtrader framework.

Classes:
    BacktraderError: Base exception for all backtrader exceptions.
    StrategySkipError: Raised to skip a strategy during optimization.
    ModuleImportError: Raised when a required module cannot be imported.
    FromModuleImportError: Raised when a from-style import fails.
    DataError: Raised for data-feed/parsing problems.
    BrokerError: Raised for broker/execution problems.
    OrderError: Raised for order-related problems (subclass of BrokerError).
    ConfigError: Raised for invalid configuration/parameters.
    ResearchError: Base class for typed native-research failures.
    ResearchConfigError: Raised for invalid research configuration.
    DatasetError: Raised for invalid or unsupported research input data.
    DependencyError: Raised when a research dependency is unavailable.
    DataQualityError: Raised when a research quality bound is exceeded.
    FactorComputationError: Raised for unexpected native factor failures.
    FactorComputationContext: Attributes strict failures to their factor context.

Example:
    Raising StrategySkipError during optimization:
    >>> class MyStrategy(bt.Strategy):
    ...     params = (('period', 20),)
    ...
    ...     def __init__(self):
    ...         if self.p.period < 5:
    ...             raise bt.errors.StrategySkipError()
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Dict, Optional, Tuple

# 'from errors import *' exports the base and the most commonly raised classes.
# The category classes are additive (new parents only); existing classes and
# their inheritance are unchanged so isinstance() checks stay compatible.
__all__ = [
    "BacktraderError",
    "StrategySkipError",
    "DataError",
    "BrokerError",
    "OrderError",
    "ConfigError",
    "FACTOR_COMPUTATION_FAILED",
    "ResearchError",
    "ResearchConfigError",
    "DatasetError",
    "DependencyError",
    "DataQualityError",
    "FactorComputationError",
    "FactorComputationContext",
    "BtApiStoreError",
    "LIVE_COMPOSITION_MIGRATION_HINTS",
    "LiveCompositionError",
    "LegacyGatewayMigrationRequiredError",
    "_ApprovalLeaseRejected",
    "BtApiMissingDependencyError",
    "BtApiProviderNotImplementedError",
    "DynamicDataLifecycleError",
    "DynamicModeConfigurationError",
    "MissingMasterClockError",
    "UnknownInstrumentError",
    "InactiveInstrumentError",
    "ArchivedDataAccessError",
    "FixedWindowBudgetExceededError",
    "PendingDrainLimitExceededError",
    "CrossDynamicDependencyError",
    "UnsupportedAnalyzerError",
    "SettlementError",
    "MasterClockCoverageError",
    "DataSourceCorruptionError",
    "CrossTradeIdConflictError",
]


# BacktraderError class
class BacktraderError(Exception):
    """Base exception for all backtrader exceptions."""


# StrategySkipError, only this class is used in cerebro
class StrategySkipError(BacktraderError):
    """Requests the platform to skip this strategy for backtesting. To be
    raised during the initialization (``__init__``) phase of the instance"""


# ModuleImportError class
class ModuleImportError(BacktraderError):
    """Raised if a class requests a module to be present to work and it cannot
    be imported"""

    def __init__(self, message, *args):
        """Initialize the ModuleImportError.

        Args:
            message: Error message.
            *args: Additional arguments.
        """
        super().__init__(message, *args)


# FromModuleImportError class
class FromModuleImportError(ModuleImportError):
    """Raised if a class requests a module to be present to work and it cannot
    be imported"""

    def __init__(self, message, *args):
        """Initialize the FromModuleImportError.

        Args:
            message: Error message.
            *args: Additional arguments.
        """
        super().__init__(message, *args)


# ---------------------------------------------------------------------------
# Business exception categories (additive, Sprint 3).
#
# These give callers a meaningful hierarchy to catch
# (e.g. ``except bt.errors.DataError``) without having to enumerate stdlib
# exceptions. They all derive from BacktraderError, so existing
# ``except BacktraderError`` handlers keep working. Nothing here changes the
# parent of a previously existing class, so isinstance() behavior is
# backward compatible.
# ---------------------------------------------------------------------------


class DataError(BacktraderError):
    """Raised for data-feed problems: loading, parsing, or alignment failures."""


class BrokerError(BacktraderError):
    """Raised for broker/execution problems: cash, margin, or matching failures."""


class OrderError(BrokerError):
    """Raised for order-related problems: invalid size/price or rejected orders."""


class ConfigError(BacktraderError):
    """Raised for invalid configuration or parameter values."""


# Native factor-research errors live here so importing the shared exception
# module never depends on the research package or its optional data stack.
FACTOR_COMPUTATION_FAILED = "FACTOR_COMPUTATION_FAILED"


def _freeze_report(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_report(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze_report(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_report(item) for item in value)
    return value


class ResearchError(BacktraderError):
    """Base class for stable, machine-readable research failures."""

    default_code = "RESEARCH_ERROR"

    def __init__(
        self,
        message: str = "",
        *,
        code: Optional[str] = None,
        report: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message or code or self.default_code)
        self.code = code or self.default_code
        self.report = _freeze_report(report or {})


class ResearchConfigError(ResearchError, ValueError):
    """Invalid or unsupported research configuration."""

    default_code = "INVALID_CONFIG"


class DatasetError(ResearchError, ValueError):
    """Invalid, incomplete, or unsupported research input data."""

    default_code = "INVALID_DATASET"


class DependencyError(ResearchError, ImportError):
    """A required runtime or public dependency is unavailable."""

    default_code = "DEPENDENCY_UNAVAILABLE"


class DataQualityError(ResearchError, ValueError):
    """A requested quality bound is exceeded by the collected dataset."""

    default_code = "LOSS_LIMIT_EXCEEDED"


class FactorComputationError(ResearchError, RuntimeError):
    """An unexpected native factor or line calculation failure.

    ``__cause__`` is kept by normal Python exception chaining. Callers should
    raise the result of :meth:`FactorComputationContext.wrap` with ``from`` the
    original exception so its type and traceback remain available.
    """

    default_code = FACTOR_COMPUTATION_FAILED

    def __init__(
        self,
        message: str = "factor computation failed",
        *,
        factor: str,
        asset: Optional[str],
        phase: str,
        code: str = FACTOR_COMPUTATION_FAILED,
        report: Optional[Mapping[str, Any]] = None,
    ) -> None:
        if not isinstance(factor, str) or not factor:
            raise TypeError("factor must be a non-empty string")
        if asset is not None and (not isinstance(asset, str) or not asset):
            raise TypeError("asset must be None or a non-empty string")
        if not isinstance(phase, str) or not phase:
            raise TypeError("phase must be a non-empty string")
        super().__init__(message, code=code, report=report)
        self.factor = factor
        self.asset = asset
        self.phase = phase


class FactorComputationContext:
    """Duck-typed strict policy context propagated through one native factor.

    The core only needs the public ``phase``, ``asset_for`` and ``wrap``
    protocol. Feed and output-line references are retained by identity so an
    error is attributed only when one asset can be identified unambiguously.
    """

    __slots__ = ("factor", "phase", "failed", "error", "_asset_by_object_id")

    def __init__(
        self,
        factor: str,
        assets_by_object: Optional[Mapping[Any, str]] = None,
        *,
        phase: str = "construct",
    ) -> None:
        if not isinstance(factor, str) or not factor:
            raise TypeError("factor must be a non-empty string")
        if not isinstance(phase, str) or not phase:
            raise TypeError("phase must be a non-empty string")
        self.factor = factor
        self.phase = phase
        self.failed = False
        self.error = None
        self._asset_by_object_id: Dict[int, str] = {}
        for obj, asset in (assets_by_object or {}).items():
            self.bind_object(obj, asset)

    def bind_object(self, obj: Any, asset: str) -> None:
        """Bind a feed or concrete output line to its declared asset name."""
        if obj is None:
            raise TypeError("cannot bind a missing object to an asset")
        if not isinstance(asset, str) or not asset:
            raise TypeError("asset must be a non-empty string")
        self._asset_by_object_id[id(obj)] = asset

    def asset_for(self, operation: Any = None) -> Optional[str]:
        """Resolve an asset from an operation or its direct data operands.

        Cross-sectional operations touching multiple assets intentionally
        return ``None``; callers must not guess one member of the panel.
        """
        if operation is None:
            return None

        found = set()
        seen = set()
        pending: Tuple[Any, ...] = (operation,)
        depth = 0
        while pending and depth < 32:
            current = pending[0]
            pending = pending[1:]
            depth += 1
            identity = id(current)
            if identity in seen:
                continue
            seen.add(identity)
            asset = self._asset_by_object_id.get(identity)
            if asset is not None:
                found.add(asset)
                continue

            children = []
            for name in ("data", "data0", "data1", "owner", "_owner"):
                candidate = getattr(current, name, None)
                if candidate is not None and candidate is not current:
                    children.append(candidate)
            for name in ("datas", "_datas", "inputs", "_inputs"):
                candidates = getattr(current, name, None)
                if isinstance(candidates, (tuple, list)):
                    children.extend(candidates)
            pending += tuple(children)

        if len(found) == 1:
            return next(iter(found))
        return None

    def wrap(
        self,
        exc: BaseException,
        *,
        phase: Optional[str] = None,
        asset: Optional[str] = None,
    ) -> FactorComputationError:
        """Build a safe structured error; preserve ``exc`` via ``raise from``."""
        if isinstance(exc, FactorComputationError):
            return exc
        selected_phase = phase or self.phase or "unknown"
        selected_asset = asset if asset is not None else self.asset_for(exc)
        report = {"exception_type": type(exc).__name__}
        return FactorComputationError(
            "factor computation failed",
            factor=self.factor,
            asset=selected_asset,
            phase=selected_phase,
            report=report,
        )


# ---------------------------------------------------------------------------
# Unified SDK Store and live-composition errors.
# ---------------------------------------------------------------------------


class BtApiStoreError(BacktraderError):
    """Base error for btapi store failures."""


LIVE_COMPOSITION_MIGRATION_HINTS: Dict[str, str] = {
    "MODE_REQUIRED": (
        "Explicitly declare mode='direct' or mode='gateway' in configuration; "
        "implicit presence-based mode selection is disabled on the composition root."
    ),
    "MODE_INVALID": "mode must be exactly 'direct' or 'gateway' (hybrid/placeholder modes are rejected).",
    "MODE_CONFLICT": "Do not mix Direct and Gateway configuration keys in the same configuration.",
    "PROCESS_MODE_CONFLICT": (
        "Single-process single-mode boundary (D62S-09a): run Direct and Gateway "
        "in separate OS processes."
    ),
    "DIRECT_SERVICE_KEY_FORBIDDEN": (
        "Direct mode forbids service passthrough keys (market_runtime_factory, "
        "forwarding_config, transport_mode); migrate to Gateway mode for service market hubs."
    ),
    "LEGACY_HYBRID_ROUTING_RETIRED": (
        "Direct+Execution hybrid routing is retired (D62S-07); export any legacy "
        "state/execution_routing.sqlite via live_state CLI and migrate empty-position to Gateway."
    ),
    "LEGACY_EXECUTION_PATH_RETIRED": (
        "Legacy execution_config / ServiceExecutionSession / ManagedExecutionAdapter paths are "
        "retired (D65-11/D62S-07); use Iteration 62 Direct write_admission + live_state or Gateway."
    ),
    "risk_requires_gateway": "Risk microservice selection is only allowed in Gateway mode.",
    "GATEWAY_CONFIGURATION_CONFLICT": (
        "Gateway mode forbids Direct provider keys (exchange_kwargs, write_admission, "
        "direct, ctp, api, api_cls, api_kwargs, backend)."
    ),
    "GATEWAY_RISK_REQUIRED": ("Strict Gateway mode requires a non-'none' Risk binding (D62S-04)."),
    "GATEWAY_EXECUTION_REQUIRED": (
        "Strict Gateway mode requires a non-'none' Execution binding (D62S-05)."
    ),
    "GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN": (
        "Strict Gateway mode routes all orders through Execution (D62S-05 A2); "
        "DIRECT_PATH bypass is forbidden."
    ),
    "GATEWAY_VENUE_UNSUPPORTED": (
        "Gateway mode currently supports CTP routes only (D63-10/D62S-08c); "
        "use Direct mode for OKX/Binance."
    ),
    "CALENDAR_SCOPE_CONFLICT": (
        "Gateway mode must use gateway_strategy.calendar_settings and forbids local "
        "calendars.feed_scope or feed/contract calendar_* overrides."
    ),
    "RUN_BINDING_MISMATCH": (
        "Store, Feed, and Broker must share the exact immutable LiveRunBinding created "
        "by the same composition root."
    ),
    "GATEWAY_READINESS_UNREACHABLE": (
        "Gateway readiness endpoint is unreachable or timed out; failing closed without Direct fallback."
    ),
    "GATEWAY_READINESS_AUTH_FAILED": (
        "Gateway readiness authentication failed; verify CURVE keys and registered principal."
    ),
    "GATEWAY_READINESS_VERSION_INCOMPATIBLE": (
        "Confirmed protocol version incompatibility with one or more Gateway services (D68-02)."
    ),
    "GATEWAY_READINESS_COMPONENT_NOT_READY": (
        "Five-component deployment readiness incomplete (verify Risk, Execution, Monitor "
        "monitor_required=true, and Runtime --run-id supervision)."
    ),
    "GATEWAY_PRINCIPAL_BYPASS_UNSAFE": (
        "Strategy principal still holds Gateway SUBMIT/RESERVE (D62S-03); revoke direct submit "
        "rights on Gateway server so only authorized Risk proxy principal can submit."
    ),
    "LIVE_STATE_MODE_MISMATCH": (
        "Strategy directory state/identity.json is bound to a different mode; cross-mode "
        "directory reuse is forbidden (R62S-11)."
    ),
    "LEGACY_EXECUTION_ROUTING_DB_UNEXPORTED": (
        "Legacy state/execution_routing.sqlite contains unresolved records; run "
        "export-legacy-execution-routing and obtain project/account owner written approval (D62S-07b)."
    ),
    "NON_LIVE_TOOL_CONFLICT": (
        "ServiceReadProxy and local_replay are standalone non-live tools (D62S-08a) "
        "and cannot enter the live composition root."
    ),
}


class LiveCompositionError(BtApiStoreError):
    """Finite, value-free configuration/composition rejection with migration hint."""

    definite_reject = True

    def __init__(self, code: str, *, detail: Optional[str] = None) -> None:
        if type(code) is not str or not code or not code.isascii():
            raise ValueError("LiveCompositionError code must be a non-empty ASCII string")
        self.code = code
        self.migration_hint = LIVE_COMPOSITION_MIGRATION_HINTS.get(
            code,
            "Review the Direct/Gateway dual-mode configuration schema before retrying.",
        )
        msg = f"{code}: {self.migration_hint}"
        if detail:
            msg = f"{code} ({detail}): {self.migration_hint}"
        super().__init__(msg)


class LegacyGatewayMigrationRequiredError(BtApiStoreError):
    """An old Store gateway/forwarding entry point requires offline migration."""

    code = "MIGRATION_REVIEW_REQUIRED"

    def __init__(self, target: str) -> None:
        self.target = str(target)
        super().__init__(
            f"BtApiStore legacy entry point {self.target!r} is retired "
            f"({self.code}); use an authenticated session runtime with a typed "
            "ServiceMarketClient, ServiceAccountClient, or ServiceExecutionClient. "
            "For managed Backtrader execution, configure "
            "a bound ServiceExecutionSessionPort "
            "and then call .run(cerebro). "
            "Keep a matching historical release when no service binding exists."
        )


class _ApprovalLeaseRejected(BtApiStoreError):
    """Definite local rejection raised before an SDK write crosses its lease."""

    definite_reject = True

    def __init__(self, code: str):
        """Record the rejection code carried by this error.

        Args:
            code: Stable machine-readable rejection reason.
        """
        self.code = code
        super().__init__(code)


class BtApiMissingDependencyError(ImportError, BtApiStoreError):
    """Raised when bt_api_py is required but unavailable."""


class BtApiProviderNotImplementedError(NotImplementedError, BtApiStoreError):
    """Raised when a provider is intentionally left as a placeholder."""


# ---------------------------------------------------------------------------
# Dynamic Data Lifecycle Management errors (Iteration 52).
# ---------------------------------------------------------------------------


class DynamicDataLifecycleError(BacktraderError, RuntimeError):
    """Base runtime error for dynamic Data lifecycle operations."""


class DynamicModeConfigurationError(ConfigError, ValueError):
    """Raised when Cerebro configuration violates the dynamic/archive capability matrix."""


class MissingMasterClockError(DynamicModeConfigurationError):
    """Raised when no fixed master-clock Data feed is registered in Cerebro.datas."""


class UnknownInstrumentError(BacktraderError, KeyError):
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


class ArchivedDataAccessError(DataError, RuntimeError):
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
