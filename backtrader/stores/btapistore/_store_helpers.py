#!/usr/bin/env python
# ruff: noqa: F401
"""Shared BtApi Store helper imports and neutral projection utilities.

This module deliberately re-exports the framework/SDK owner symbols consumed by
the function modules. It does not define Store lifecycle or account authority.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import datetime as _dt
import functools
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, cast

from ...errors import (
    BtApiMissingDependencyError,
    BtApiProviderNotImplementedError,
    BtApiStoreError,
    LegacyGatewayMigrationRequiredError,
    LiveCompositionError,
    _ApprovalLeaseRejected,
)
from ...utils.bar_projection import normalize_bar as _normalize_bar
from ...utils.coercion import coerce_float as _coerce_float
from ...utils.log_message import get_logger
from ...utils.redaction import masked_copy as _masked_copy_impl
from ...utils.redaction import redact_diagnostic as _redact_diagnostic
from ...utils.runtime_redaction import credential_values as _runtime_credential_values
from ...utils.runtime_redaction import is_sensitive_key as _runtime_is_sensitive_key
from ...utils.runtime_redaction import redact_runtime_value as _runtime_redact_value
from ...utils.runtime_redaction import replace_secret_values as _runtime_replace_secrets
from ...utils.runtime_redaction import sanitize_exception as _runtime_sanitize_exception
from ...utils.tick_snapshot import snapshot_tick as _snapshot_tick
from ._account_balance_projection import (
    project_account_balance_snapshot as _project_account_balance_snapshot,
)
from ._account_balance_projection import (
    project_sdk_account_push_values as _project_sdk_account_push_values,
)
from ._account_balance_projection import (
    project_venue_balance_snapshot as _project_venue_balance_snapshot,
)
from ._account_balance_projection import (
    require_single_balance_currency as _require_single_balance_currency,
)
from ._account_position_projection import (
    project_store_account_positions as _project_store_account_positions,
)
from ._bar_history_cache import StoreBarHistoryCache, history_timeframe
from ._contract_metadata import (
    StoreContractMetadataCache,
)
from ._contract_metadata import (
    bounded_metadata_probe_shutdown_proven as _bounded_metadata_probe_shutdown_proven,
)
from ._contract_metadata import configure_bounded_metadata_probe_sdk_market_data_only
from ._contract_metadata import contract_metadata_aliases as _contract_metadata_aliases
from ._contract_metadata import verify_bounded_metadata_probe_sdk_market_data_only
from ._latest_tick_cache import StoreLatestTickCache
from ._live_bar_queue import StoreLiveBarQueue
from ._market_delivery_state import StoreMarketDeliveryState
from ._store_execution_binding_registry import StoreExecutionBindingRegistry
from ._tick_stream_resync import TickStreamResyncPolicy
from .account_risk_state import (
    read_store_account_risk_snapshot as _read_store_account_risk_snapshot,
)
from .bounded_metadata_probe import run_store_metadata_probe as _run_store_metadata_probe
from .btapi_composition import (
    GatewayReadinessProof,
    LiveRunBinding,
    verify_run_binding,
)
from .command_completion_projection import unsent_command_completion as _project_unsent_completion
from .managed_execution import (
    ManagedExecutionAdapter,
    ManagedExecutionAdapterError,
    require_managed_cancel,
    require_managed_execution_adapter,
)
from .order_preflight import _StoreOrderPreflightContext
from .reconciliation_projection import apply_reconcile_snapshot as _apply_reconcile_snapshot
from .reconciliation_projection import verify_order_reconciliation as _verify_order_reconciliation
from .reconciliation_projection import (
    verify_reconciliation_snapshot as _verify_reconciliation_snapshot,
)
from .sdk_command_runtime import SdkCommandRuntime
from .sdk_correlated_order_adapter import (
    SdkCorrelatedOrderAdapter,
)
from .sdk_correlated_order_adapter import (
    prepare_store_order_correlation as _prepare_store_order_correlation,
)
from .sdk_correlated_order_adapter import (
    resolve_store_order_request_context as _resolve_store_order_request_context,
)
from .sdk_execution import SdkExecutionCoordinator
from .sdk_reconciliation_adapter import SdkReconciliationAdapter
from .store_event_batch import (
    StoreEventBatchCoordinator,
    StoreEventBatchError,
)
from .store_event_dispatch import (
    dispatch_store_sdk_event_locked as _dispatch_store_sdk_event_locked,
)
from .store_event_dispatch import (
    dispatch_store_sdk_events_locked as _dispatch_store_sdk_events_locked,
)
from .store_event_dispatch import poll_store_sdk_events as _poll_store_sdk_events
from .store_event_dispatch import (
    preflight_store_sdk_event_batch as _preflight_store_sdk_event_batch,
)
from .store_event_dispatch import (
    require_store_event_dispatch_contracts as _require_store_event_dispatch_contracts,
)
from .store_event_notifier import StoreEventNotifier
from .store_lifecycle import ensure_store_api_ready as _ensure_store_api_ready
from .store_lifecycle import prepare_store_sdk_start as _prepare_store_sdk_start
from .store_lifecycle import start_store as _start_store
from .store_lifecycle import stop_store as _stop_store
from .store_lifecycle import stop_synchronous_store_sdk as _stop_synchronous_store_sdk
from .store_order_projection import extract_dataname as _project_dataname
from .store_order_projection import order_to_payload as _project_order_to_payload
from .store_order_projection import order_type_to_payload as _project_order_type_to_payload
from .store_order_projection import project_broker_runtime_event as _project_broker_runtime_event
from .store_route_policy import StoreRouteIdentityPolicy
from .unverified_order_projection import (
    project_store_unverified_order_event as _project_store_unverified_order_event,
)
from .unverified_order_projection import (
    record_store_unverified_execution_event as _record_store_unverified_execution_event,
)

logger = get_logger(__name__)

_LOGGING_HEALTH: "collections.Counter[str]" = collections.Counter()

# Iteration 65: the Store-owned SDK Execution routing composition. A strategy
# whose parsed service configuration selects routing owns one durable router
# over this SQLite file inside its own strategy state directory; the file is
# local-only, created once and reused across restarts.
EXECUTION_ROUTING_DB_FILENAME = "execution_routing.sqlite"
# The Gateway intent lifetime the router attaches to each persisted parent.
# The SDK accepts (0, 30]; nothing here derives it from account-wide values.
EXECUTION_ROUTING_TTL_SECONDS = 10.0


async def _run_in_thread(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run synchronous SDK work off the event loop on Python 3.8 and later.

    ``asyncio.to_thread`` was added in Python 3.9. Its fallback preserves the
    default executor and ``ContextVar`` propagation used by that API.
    """
    to_thread = getattr(asyncio, "to_thread", None)
    if to_thread is not None:
        return await to_thread(func, *args, **kwargs)

    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    call = functools.partial(context.run, func, *args, **kwargs)
    return await loop.run_in_executor(None, call)


def _safe_log(level: str, message: str, *args: Any) -> None:
    """Write a diagnostic without allowing a broken sink into trading control flow."""
    try:
        getattr(logger, level)(_redact_diagnostic(message), *map(_redact_diagnostic, args))
    except Exception:
        # No logging here by design: the sink itself just failed; calling the
        # logger again would raise before the health counter is incremented.
        _LOGGING_HEALTH["logging_errors"] += 1


_COMMAND_PRIORITY = {
    "reconcile": 0,
    "cancel": 1,
    "close": 2,
    "open": 3,
}


def _contract_mapping(value: Any, contract_name: str) -> Dict[str, Any]:
    """Convert a public SDK mapping/dataclass without importing venue schemas."""
    from bt_api_py.contract_mapping import contract_mapping as _project_contract_mapping

    return _project_contract_mapping(
        value,
        contract_name,
        error_type=BtApiStoreError,
    )


def _sdk_cross_venue_contracts():
    """Load public SDK validation primitives without a core import dependency.

    Backtrader's generic Store remains importable without the optional SDK.
    When it is configured for ``provider='btapi'``, validation comes from the
    SDK's public cross-venue contract rather than a local venue-schema copy.
    """

    try:
        from bt_api_py.cross_venue import (
            CrossVenueValueError,
            coerce_funding_snapshot,
            normalize_orderbook_evidence,
        )
    except ImportError as exc:
        _safe_log("error", "btapistore:323 re-raising ImportError")
        raise BtApiMissingDependencyError(
            "BtApiStore cross-venue validation requires bt_api_py"
        ) from exc
    return CrossVenueValueError, coerce_funding_snapshot, normalize_orderbook_evidence


_PLACEHOLDER_PROVIDERS = frozenset({"futu", "oanda", "vc"})
_BACKENDS = frozenset({"direct"})
_UTC = _dt.timezone.utc
_WRITE_ROUTE_API_UNSET = object()


@dataclass(frozen=True)
class _CalendarStatusUnavailable:
    """Store-side failure; successful route observations stay SDK-owned."""

    status: str = "UNKNOWN"
    reason: str = "UNAVAILABLE"


@dataclass(frozen=True)
class _InstrumentStatusUnavailable:
    """Store-side failure of one status composition; it is never ``TRADABLE``.

    ``reason_code`` is one finite Store code.  The fields the direct-order gate
    reads mirror the SDK composition so both answers can be handled uniformly;
    nothing here is derived from a provider value or an account-wide default.
    """

    reason_code: str
    state: str = "UNKNOWN"
    session_phase: str = "UNKNOWN"
    observation_state: str = "UNKNOWN"
    calendar_state: str = "MISSING"
    calendar_reason: Optional[str] = None
    authorizes_trading: bool = False


def _safe_calendar_mixed_provenance(result, venue, kind, product, contract, trading_day):
    """Check query attribution consistency; digest shapes do not authenticate its source."""

    def exact(actual, expected):
        if type(actual) is not type(expected):
            return False
        if type(expected) is dict:
            return set(actual) == set(expected) and all(
                exact(actual[key], value) for key, value in expected.items()
            )
        return actual == expected

    provenance = result.simulation_provenance
    if (
        type(provenance) is not dict
        or set(provenance)
        != {
            "schema",
            "environment",
            "alignment",
            "target",
            "windows",
            "evidence_locator",
            "semantic_sha256",
            "evidence_sha256",
        }
        or provenance["schema"] != "bt_api.calendar-mixed-window-provenance/2"
        or provenance["environment"] != "SIMULATION_ONLY"
        or provenance["alignment"] != "REPEAT_OVER_MOCK_OWNER_DAY_MAPPING"
    ):
        return False
    digest = r"[0-9a-f]{64}"
    if any(
        type(provenance[key]) is not str or re.fullmatch(digest, provenance[key]) is None
        for key in ("semantic_sha256", "evidence_sha256")
    ):
        return False
    locator = provenance["evidence_locator"]
    if (
        type(locator) is not dict
        or set(locator)
        != {
            "candidate_id",
            "parent_candidate_id",
            "observation_id",
            "observation_run_id",
            "capture_id",
            "response_digest",
        }
        or any(
            type(locator[key]) is not str or re.fullmatch(r"[0-9a-f]{32}", locator[key]) is None
            for key in (
                "candidate_id",
                "parent_candidate_id",
                "observation_id",
                "observation_run_id",
            )
        )
        or type(locator["capture_id"]) is not str
        or re.fullmatch(r"akshare\.capture\.[0-9a-f]{32}", locator["capture_id"]) is None
        or type(locator["response_digest"]) is not str
        or re.fullmatch(digest, locator["response_digest"]) is None
    ):
        return False
    target = provenance["target"]
    if (
        type(target) is not dict
        or set(target) != {"venue", "kind", "product", "mock_contract", "valid_from", "valid_to"}
        or (target["venue"], target["kind"], target["product"], target["mock_contract"])
        != (venue, kind, product, contract)
        or kind != "future"
        or not contract.startswith("mock_")
    ):
        return False
    try:
        first, last = (_dt.date.fromisoformat(target[key]) for key in ("valid_from", "valid_to"))
        if (
            any(
                type(target[key]) is not str or target[key] != value.isoformat()
                for key, value in (("valid_from", first), ("valid_to", last))
            )
            or not first <= trading_day <= last
        ):
            return False
    except (TypeError, ValueError):
        return False
    rows = provenance["windows"]
    if (
        type(rows) is not list
        or len(rows) != len(result.windows)
        or not {"AKSHARE.simulation_unverified", "MOCK.simulation_only"} <= set(result.source_ids)
    ):
        return False
    windows = {window.window_id: window for window in result.windows}
    if len(windows) != len(result.windows):
        return False
    seen = set()
    for row in rows:
        if (
            type(row) is not dict
            or set(row)
            != {"scope", "window_id", "source_type", "fields", "observation", "simulation"}
            or type(row["window_id"]) is not str
            or row["window_id"] in seen
            or row["window_id"] not in windows
            or row["scope"] not in ("DAY", "NIGHT")
            or row["source_type"] not in ("AKSHARE", "MOCK")
        ):
            return False
        seen.add(row["window_id"])
        window = windows[row["window_id"]]
        offset = (window.end_local.date() - window.start_local.date()).days
        if (
            offset not in (0, 1)
            or (row["scope"] == "DAY" and (offset != 0 or window.start_local.date() != trading_day))
            or (row["scope"] == "NIGHT" and window.start_local.date() >= trading_day)
        ):
            return False
        basis = "AKSHARE_SYNTAX_CANDIDATE" if row["source_type"] == "AKSHARE" else "MOCK_ASSUMPTION"
        transition = (
            ("EXPLICIT_NEXT_DAY" if offset else "SAME_CLOCK_DAY")
            if row["source_type"] == "AKSHARE"
            else offset
        )
        if (
            not exact(
                row["fields"],
                {
                    "scope": {"value": row["scope"], "basis": basis},
                    "start": {"value": window.start_local.strftime("%H:%M"), "basis": basis},
                    "end": {"value": window.end_local.strftime("%H:%M"), "basis": basis},
                    "day_transition": {"value": transition, "basis": basis},
                },
            )
            or window.start_local.second
            or window.start_local.microsecond
            or window.end_local.second
            or window.end_local.microsecond
            or not exact(
                row["observation"],
                dict.fromkeys(
                    ("phase", "identity", "effective_period", "trading_day", "coverage"), "UNKNOWN"
                ),
            )
            or not exact(
                row["simulation"],
                {
                    "phase": {"value": window.phase, "basis": "MOCK_ASSUMPTION"},
                    "timezone": {"value": "Asia/Shanghai", "basis": "MOCK_ASSUMPTION"},
                    "local_date": {"value": "UNKNOWN", "basis": "UNKNOWN"},
                    "trading_day": {"value": "UNKNOWN", "basis": "UNKNOWN"},
                    "night_ownership": {"value": "UNKNOWN", "basis": "UNKNOWN"},
                },
            )
        ):
            return False
    return seen == set(windows)


def _safe_calendar_observation(value, status_type):
    """Accept only the SDK's bounded public status vocabulary and identifiers."""
    if type(value) is not status_type:
        return False
    enums = {
        "status": {"UNKNOWN", "OBSERVED_UNAUTHENTICATED"},
        "reason": {
            "INVALID_ROUTE",
            "ROUTE_UNCONFIGURED",
            "CURRENT_UNAVAILABLE",
            "CONFIGURATION_CHANGED",
            "CURRENT_RECEIPTS_CONSISTENT",
        },
        "published": {"UNKNOWN", "CURRENT_OBSERVED"},
        "coverage_status": {"UNKNOWN", "NOT_PRESENT", "DECLARED_UNVERIFIED"},
        "bound": {"NOT_BOUND"},
        "binding_reason": {"RUNTIME_BINDING_NOT_IMPLEMENTED"},
        "source_authentication": {"NOT_PROVEN"},
        "identity_authentication": {"NOT_PROVEN"},
        "route_mapping": {"CALLER_DECLARED_ONLY"},
        "publication_authentication": {"NOT_PROVEN"},
        "durability": {"UNCONFIRMED"},
        "observation": {"CURRENT_NOT_PINNED"},
    }
    if any(
        type(getattr(value, field)) is not str or getattr(value, field) not in choices
        for field, choices in enums.items()
    ):
        return False
    for field in ("publication_id", "version_id"):
        field_value = getattr(value, field)
        if field_value is not None and (
            type(field_value) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", field_value) is None
        ):
            return False
    for field in ("publication_sha256", "content_sha256"):
        field_value = getattr(value, field)
        if field_value is not None and (
            type(field_value) is not str or re.fullmatch(r"[0-9a-f]{64}", field_value) is None
        ):
            return False
    identity_fields = (
        value.publication_id,
        value.version_id,
        value.publication_sha256,
        value.content_sha256,
    )
    if value.status == "OBSERVED_UNAUTHENTICATED":
        return (
            value.reason == "CURRENT_RECEIPTS_CONSISTENT"
            and value.published == "CURRENT_OBSERVED"
            and value.coverage_status in {"NOT_PRESENT", "DECLARED_UNVERIFIED"}
            and all(field is not None for field in identity_fields)
        )
    return (
        value.reason
        in {"INVALID_ROUTE", "ROUTE_UNCONFIGURED", "CURRENT_UNAVAILABLE", "CONFIGURATION_CHANGED"}
        and value.published == "UNKNOWN"
        and value.coverage_status == "UNKNOWN"
        and all(field is None for field in identity_fields)
    )


def _is_supported_api_facade(api: Any) -> Tuple[bool, bool]:
    """Return ``(is_bt_api, is_read_proxy)`` for the public Store entrypoints.

    The SDK protocol validates the provider-neutral call shape only.  It does
    not attest route authority or grant write capability; SDK typed command
    methods retain those checks.  The separate Backtrader ``ServiceReadProxy``
    remains available for its documented read-only use.
    """
    if api is None:
        return False, False
    try:
        from backtrader.stores.btapistore.service_read_proxy import ServiceReadProxy
    except ImportError:
        ServiceReadProxy = None
    if ServiceReadProxy is not None and type(api) is ServiceReadProxy:
        return False, True
    try:
        from bt_api_py.facade_protocol import is_unified_bt_api_facade
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.facade_protocol.UnifiedBtApiFacade is required"
        ) from exc
    return bool(is_unified_bt_api_facade(api)), False


def _is_gateway_provider(provider: Any) -> bool:
    text = str(provider or "").strip().lower()
    return text == "gateway" or text.endswith("_gateway")


def _legacy_gateway_entrypoint(provider: Any, backend: Any = None) -> Optional[str]:
    backend_text = str(backend or "").strip().lower()
    provider_text = str(provider or "").strip().lower()
    if backend_text in {"gateway", "forwarding"}:
        return f"backend={backend_text!r}"
    if provider_text == "forwarding":
        return "provider='forwarding'"
    if _is_gateway_provider(provider_text):
        return f"provider={provider_text!r}"
    return None


def _resolve_backend(provider: Any, backend: Any = None) -> str:
    legacy_entrypoint = _legacy_gateway_entrypoint(provider, backend)
    if legacy_entrypoint is not None:
        raise LegacyGatewayMigrationRequiredError(legacy_entrypoint)
    text = str(backend or "").strip().lower()
    if text:
        if text not in _BACKENDS:
            raise ValueError(f"Unsupported BtApiStore backend {backend!r}")
        return text
    return "direct"
