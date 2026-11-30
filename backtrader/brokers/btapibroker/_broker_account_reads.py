"""Broker account, strategy-book and explicit execution-observation reads.

The Store/SDK retains account authority and evidence. These functions only
project the existing Broker's validated snapshots, never fall back to another
account when a strategy-scoped read is unavailable.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal

from ...broker import BrokerBase
from ._broker_logging import _safe_log


def _account_risk_snapshot_unavailable(broker, error_code="account_risk_snapshot_unavailable"):
    """Build the stable fail-closed shape when no callback snapshot is usable."""

    routes_method = getattr(broker.store, "get_symbol_routes", None)
    try:
        routes = routes_method() if callable(routes_method) else {}
    except Exception as exc:
        _safe_log("warning", "btapibroker:account-risk route lookup failed")
        broker._sanitize_exception(exc)
        routes = {}
    if not isinstance(routes, Mapping):
        routes = {}
    venues = sorted(
        {
            str(venue).partition("___")[0].strip().lower()
            for venue in (routes or {}).values()
            if str(venue).strip()
        }
    )
    return {
        "baseline_equity": None,
        "current_equity": None,
        "realized_net": None,
        "configured_venues": venues,
        "generation": 0,
        "fencing_epoch": 0,
        "as_of_monotonic_ns": 0,
        "identity_binding_sha256": "",
        "durable": False,
        "trading_blocked": True,
        "evidence_complete": False,
        "evidence_errors": [error_code],
        "error_code": error_code,
    }


def _get_callback_account_risk_snapshot(broker):
    """Read the Store's atomic callback state, without inspecting SDK summary.

    Returns ``None`` only for a legacy Store that has not implemented the
    combined local-state API.  Any malformed or failed combined read is
    itself a fail-closed result, so callers must not fall back to a possibly
    blocking ``get_execution_summary`` read.
    """

    method = getattr(broker.store, "get_callback_account_risk_state", None)
    if not callable(method):
        return None
    try:
        callback_state = method()
    except Exception as exc:
        _safe_log("warning", "btapibroker:callback account-risk state read failed")
        broker._sanitize_exception(exc)
        return broker._account_risk_snapshot_unavailable("account_risk_callback_state_read_failed")
    if not isinstance(callback_state, Mapping):
        return broker._account_risk_snapshot_unavailable("account_risk_callback_state_invalid")

    snapshot = callback_state.get("snapshot")
    if not isinstance(snapshot, Mapping):
        return broker._account_risk_snapshot_unavailable("account_risk_callback_snapshot_invalid")
    safe_snapshot = deepcopy(broker._redact_runtime_value(dict(snapshot)))
    refresh_state = callback_state.get("refresh_state")
    entry_allowed = callback_state.get("entry_allowed")
    if type(entry_allowed) is not bool:
        return broker._account_risk_snapshot_incomplete(
            safe_snapshot, "account_risk_callback_state_invalid"
        )
    if refresh_state == "current":
        if (
            entry_allowed is False
            and safe_snapshot.get("evidence_complete") is True
            and safe_snapshot.get("trading_blocked") is False
        ):
            return broker._account_risk_snapshot_incomplete(
                safe_snapshot, "account_risk_callback_entry_not_allowed"
            )
        return safe_snapshot

    state_errors = {
        "refresh_pending": "account_risk_refresh_in_progress",
        "refresh_rejected": "account_risk_refresh_queue_rejected",
        "refresh_failed": "account_risk_refresh_queue_failed",
        "refresh_unavailable": "account_risk_refresh_unavailable",
    }
    error_code = state_errors.get(refresh_state, "account_risk_callback_state_invalid")
    return broker._account_risk_snapshot_incomplete(safe_snapshot, error_code)


def get_account_risk_snapshot(broker):
    """Return durable SDK account-loss evidence without local synthesis."""
    use_callback_cache = broker._uses_async_commands() and bool(
        getattr(broker.store, "_started", False)
    )
    if use_callback_cache:
        combined_snapshot = broker._get_callback_account_risk_snapshot()
        if combined_snapshot is not None:
            return combined_snapshot
    method_name = (
        "get_cached_account_risk_snapshot" if use_callback_cache else "get_account_risk_snapshot"
    )
    method = getattr(broker.store, method_name, None)
    if callable(method):
        try:
            snapshot = method()
        except Exception as exc:
            _safe_log("warning", "btapibroker:2424 fallback on Exception")
            broker._sanitize_exception(exc)
            snapshot = None
        if isinstance(snapshot, dict):
            safe_snapshot = deepcopy(broker._redact_runtime_value(snapshot))
            if not use_callback_cache:
                return safe_snapshot

            summary_method = getattr(broker.store, "get_execution_summary", None)
            if not callable(summary_method):
                return broker._account_risk_snapshot_incomplete(
                    safe_snapshot, "execution_summary_unavailable"
                )
            try:
                summary = broker._redact_runtime_value(summary_method())
            except Exception as exc:
                _safe_log("warning", "btapibroker:2473 fallback on Exception")
                broker._sanitize_exception(exc)
                return broker._account_risk_snapshot_incomplete(
                    safe_snapshot, "execution_summary_read_failed"
                )
            if not isinstance(summary, Mapping):
                return broker._account_risk_snapshot_incomplete(
                    safe_snapshot, "execution_summary_invalid"
                )

            refresh_marker = "account_risk_refresh_in_progress"
            refresh_pending = summary.get(refresh_marker) is True
            if "evidence_errors" not in summary:
                return broker._account_risk_snapshot_incomplete(
                    safe_snapshot,
                    refresh_marker if refresh_pending else "execution_summary_invalid",
                )

            error_values = summary["evidence_errors"]
            if isinstance(error_values, Mapping):
                has_refresh_marker = (
                    refresh_pending
                    or refresh_marker in error_values
                    or any(value == refresh_marker for value in error_values.values())
                )
            elif isinstance(error_values, str):
                has_refresh_marker = refresh_pending or error_values == refresh_marker
            elif isinstance(error_values, (list, tuple, set, frozenset)):
                if any(not isinstance(value, str) for value in error_values):
                    return broker._account_risk_snapshot_incomplete(
                        safe_snapshot, "execution_summary_invalid"
                    )
                has_refresh_marker = refresh_pending or refresh_marker in error_values
            else:
                return broker._account_risk_snapshot_incomplete(
                    safe_snapshot, "execution_summary_invalid"
                )

            if has_refresh_marker:
                return broker._account_risk_snapshot_incomplete(safe_snapshot, refresh_marker)
            return safe_snapshot

    return broker._account_risk_snapshot_unavailable()


def get_order_reconciliation_state(broker, order_or_ref):
    """Return the public unknown/cancel convergence state for one local order."""
    order = order_or_ref
    if not hasattr(order_or_ref, "info"):
        order = broker.orders.get(order_or_ref)
    if order is None:
        return None
    return deepcopy(
        broker._redact_runtime_value(
            {
                "bt_order_ref": getattr(order, "ref", None),
                "exchange_name": broker._order_info_get(order, "exchange_name"),
                "client_order_id": broker._order_info_get(order, "client_order_id"),
                "execution_unknown": bool(
                    broker._order_info_get(order, "execution_unknown", False)
                ),
                "cancel_execution_unknown": bool(
                    broker._order_info_get(order, "cancel_execution_unknown", False)
                ),
                "cancel_intent_active": bool(
                    broker._order_info_get(order, "cancel_intent_active", False)
                ),
                "reconcile_requested": bool(
                    broker._order_info_get(order, "reconcile_requested", False)
                ),
                "reconcile_attempts": int(
                    broker._order_info_get(order, "reconcile_attempts", 0) or 0
                ),
                "reconcile_exhausted": bool(
                    broker._order_info_get(order, "reconcile_exhausted", False)
                ),
                "cancel_retry_attempts": int(
                    broker._order_info_get(order, "cancel_retry_attempts", 0) or 0
                ),
                "cancel_retry_exhausted": bool(
                    broker._order_info_get(order, "cancel_retry_exhausted", False)
                ),
            }
        )
    )


def get_approval_lease_status(broker):
    """Return non-secret counters for the signed demo execution lease."""
    with broker._approval_lock:
        operation_count = broker._approval_operation_count
    return {
        "enabled": broker._approval_expires_at_utc is not None,
        "expires_at_utc": broker.p.approval_expires_at_utc,
        "maximum_order_count": broker._approval_max_order_count,
        "operation_count": operation_count,
    }


def get_strategy_allocation(broker, strategy_id: str):
    """Return a local managed risk snapshot for advisory strategy sizing.

    This read never refreshes cash, positions, or provider balances.
    ``getcash`` and ``getvalue`` retain their account-level semantics.
    """

    reader = getattr(broker.store, "get_strategy_allocation", None)
    if not callable(reader):
        raise ValueError("managed strategy allocation reader is unavailable")
    return reader(strategy_id)


def get_strategy_account_book_view(broker, *, strategy_ref: str, account_ref: str):
    """Return a service-authorized, explicitly bound strategy book view.

    The ordinary Broker getters remain account-level. A caller that needs
    strategy attribution must name both identities, and the active
    service query route must grant that exact strategy/account pair.
    """

    session = broker._service_execution_session
    if session is None:
        raise ValueError("strategy account-book view requires an active service session")
    return session.strategy_account_book_view(
        strategy_ref=strategy_ref,
        account_ref=account_ref,
    )


def bind_strategy_account_book(
    broker,
    strategy,
    *,
    strategy_ref: str,
    account_ref: str,
):
    """Attach one configured read-only book view to its actual Strategy.

    The Strategy must supply matching ``strategy_ref`` and ``account_ref``
    parameters and must already use this Broker. This operation does not
    change order routing or the account-level Broker getters.
    """

    session = broker._service_execution_session
    if session is None:
        raise ValueError("strategy account-book binding requires an active service session")
    return session.bind_strategy_account_book(
        strategy,
        strategy_ref=strategy_ref,
        account_ref=account_ref,
    )


def bind_direct_strategy_account_book(broker, strategy, reader):
    """Attach a direct-mode strategy book view to its actual Strategy.

    ``reader`` is an SDK direct reader (for example
    ``bt_api_py.strategy_ledger.StrategyLedgerReader``)
    exposing ``strategy_ref``, ``account_ref`` and ``snapshot()``. The
    Strategy's ``strategy_ref``/``account_ref`` parameters must match the
    reader, the Strategy must use this Broker, and one Strategy can bind
    one view only. A service session, when active, stays the sole owner of
    strategy books, so direct binding is refused there. Ordinary Broker
    getters keep their account-level semantics.
    """

    from backtrader.strategy import Strategy

    from .service_strategy_account_book import DirectStrategyAccountBookView

    if broker._service_execution_session is not None:
        raise ValueError("strategy books are owned by the active service session")
    if not isinstance(strategy, Strategy):
        raise ValueError("a real Strategy instance is required")
    if getattr(strategy, "broker", None) is not broker:
        raise ValueError("strategy does not use this broker")
    view = DirectStrategyAccountBookView(reader)
    params = getattr(strategy, "p", None)
    if (
        getattr(params, "strategy_ref", None) != view.strategy_ref
        or getattr(params, "account_ref", None) != view.account_ref
    ):
        raise ValueError("strategy identity does not match the account-book reader")
    key = (view.strategy_ref, view.account_ref)

    # Iteration 60 G4: bind under the financial scope lock, so the bind
    # cannot interleave with an Analyzer financial callback tree.
    from backtrader.account_book import FINANCIAL_SCOPE_LOCK, bind_account_book

    namespace = object.__getattribute__(broker, "__dict__")
    with FINANCIAL_SCOPE_LOCK:
        bound = namespace.setdefault("_direct_strategy_books", {})
        owner = bound.get(key)
        if owner is not None and owner is not strategy:
            raise ValueError("strategy account book is already bound to another strategy")
        token = object()
        try:
            bind_account_book(strategy, view, require_empty=True, owner=token)
        except RuntimeError as error:
            if str(error) == "STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND":
                raise ValueError("strategy already has an account book") from None
            raise
        bound[key] = strategy
        namespace.setdefault("_direct_strategy_book_claims", {})[key] = (strategy, view, token)
    return view


def capture_direct_strategy_book_claims(broker):
    """Capture this stop's claims so it cannot release a later binding."""
    from backtrader.account_book import FINANCIAL_SCOPE_LOCK

    namespace = object.__getattribute__(broker, "__dict__")
    with FINANCIAL_SCOPE_LOCK:
        return tuple((namespace.get("_direct_strategy_book_claims") or {}).items())


def release_direct_strategy_book_claims(broker, claims):
    """Remove only the captured views; the reader itself remains borrowed."""
    from backtrader.account_book import FINANCIAL_SCOPE_LOCK, unbind_account_book

    namespace = object.__getattribute__(broker, "__dict__")
    with FINANCIAL_SCOPE_LOCK:
        current = namespace.get("_direct_strategy_book_claims") or {}
        bound = namespace.get("_direct_strategy_books") or {}
        for key, claim in claims:
            if current.get(key) is not claim:
                continue
            strategy, view, token = claim
            unbind_account_book(strategy, view, owner=token)
            current.pop(key, None)
            if bound.get(key) is strategy:
                bound.pop(key, None)


def bind_strategy_execution_group(broker, strategy):
    """Bind this real Strategy to an explicitly configured group route."""

    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("strategy group binding requires an active service session")
    return broker.store.bind_strategy_execution_group(strategy, broker)


def submit_group_order(broker, strategy, intent):
    """Submit one typed group intent without degrading it to ordinary orders."""

    if broker._is_market_data_only():
        broker._record_market_data_only_rejection("submit")
        raise ValueError("market_data_only")
    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group submission requires an active service session")
    return broker.store.submit_group_order(strategy, broker, intent)


def query_group_order(broker, strategy, group_id):
    """Read the coordinator snapshot for one existing group ID."""

    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group query requires an active service session")
    return broker.store.query_group_order(strategy, broker, group_id)


def submit_group_roll_exit(broker, strategy, group_id, source_leg_id, limit_price):
    """Request a source-bound group CLOSE through the coordinator."""

    if broker._is_market_data_only():
        broker._record_market_data_only_rejection("submit")
        raise ValueError("market_data_only")
    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group roll-exit requires an active service session")
    return broker.store.submit_group_roll_exit(
        strategy, broker, group_id, source_leg_id, limit_price
    )


def query_group_roll_exit(broker, strategy, action_id):
    """Read a roll-exit status projection without creating or submitting work."""

    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group roll-exit query requires an active service session")
    return broker.store.query_group_roll_exit(strategy, broker, action_id)


def recover_group_order(broker, strategy, group_id, cursor=None, *, limit=32):
    """Query the original group ID and continue the durable Monitor cursor."""

    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group recovery requires an active service session")
    return broker.store.recover_group_order(strategy, broker, group_id, cursor, limit=limit)


def read_group_residuals(broker, strategy, cursor=None, *, limit=32):
    """Read a repeatable residual page without mutating Monitor delivery state."""

    session = broker._service_execution_session
    if session is None or broker.store is None:
        raise ValueError("group residual read requires an active service session")
    return broker.store.read_group_residuals(strategy, broker, cursor, limit=limit)


def gateway_financial_unavailable(broker):
    """Report why an explicit Gateway account view has no financial values."""
    if not getattr(broker.store, "_gateway_mode", False):
        return {}
    return {
        "cash": "GATEWAY_ACCOUNT_CASH_UNAVAILABLE",
        "value": "GATEWAY_ACCOUNT_VALUE_UNAVAILABLE",
        "position_price": "GATEWAY_STRATEGY_POSITION_PRICE_UNAVAILABLE",
    }


def getcash(broker) -> float:
    """Return current available cash."""
    if getattr(broker.store, "_gateway_mode", False):
        if broker.__dict__.get("_gateway_stream_binding") is None:
            broker._gateway_auto_bind()
        return float("nan")
    if broker._direct_active():
        return broker._cash
    if not broker._uses_async_commands():
        broker._refresh_account(force=bool(broker.p.force_refresh_queries), raise_errors=True)
    return broker._cash


def getvalue(broker, datas=None) -> float:
    """Return current portfolio value."""
    if getattr(broker.store, "_gateway_mode", False):
        if broker.__dict__.get("_gateway_stream_binding") is None:
            broker._gateway_auto_bind()
        return float("nan")
    if broker._direct_active():
        return broker._value
    if not broker._uses_async_commands():
        broker._refresh_account(force=bool(broker.p.force_refresh_queries), raise_errors=True)
    return broker._value


def getposition(broker, data, clone=True, side=None):
    """Return the cached position for a given data feed."""
    if getattr(broker.store, "_gateway_mode", False):
        if broker.__dict__.get("_gateway_stream_binding") is None:
            broker._gateway_auto_bind()
        raise RuntimeError("GATEWAY_ACCOUNT_POSITION_UNAVAILABLE")
    if broker._direct_active():
        return broker._direct_getposition(data, clone=clone, side=side)
    if not broker._uses_async_commands():
        broker._sync_positions(force=bool(broker.p.force_refresh_queries), raise_errors=True)
    if side is not None:
        if not broker._is_dual_side_mode():
            raise ValueError("side-specific getposition() is only available in dual_side mode")
        position = broker._get_leg_position(data, side)
    else:
        key = broker._position_key(data)
        position = (
            broker._sync_net_position(data)
            if broker._is_dual_side_mode()
            else broker.positions[key]
        )
    return position.clone() if clone else position


def get_strategy_position(broker, strategy, data, side=None):
    if not getattr(broker.store, "_gateway_mode", False):
        return BrokerBase.get_strategy_position(broker, strategy, data, side=side)
    if broker.__dict__.get("_gateway_stream_binding") is None:
        broker._gateway_auto_bind(strategy)
    binding = broker.__dict__.get("_gateway_stream_binding")
    if binding is None or binding.strategy is not strategy:
        raise RuntimeError("GATEWAY_STRATEGY_BINDING_UNAVAILABLE")
    return broker._gateway_position_view(data, side)


def get_strategy_cash(broker, strategy, *, currency=None):
    if not getattr(broker.store, "_gateway_mode", False):
        return BrokerBase.get_strategy_cash(broker, strategy, currency=currency)
    return broker._gateway_strategy_financial(strategy, currency, "cash")


def get_strategy_value(broker, strategy, *, datas=None, currency=None):
    if not getattr(broker.store, "_gateway_mode", False):
        return BrokerBase.get_strategy_value(broker, strategy, datas=datas, currency=currency)
    if datas is not None:
        raise RuntimeError("GATEWAY_STRATEGY_VALUE_UNAVAILABLE")
    return broker._gateway_strategy_financial(strategy, currency, "value")


def _gateway_strategy_financial(broker, strategy, currency, field):
    from bt_api_py.gateway_strategy_financial import (
        GatewayStrategyFinancialObservation,
        GatewayStrategyFinancialResult,
    )

    if broker.__dict__.get("_gateway_stream_binding") is None:
        broker._gateway_auto_bind(strategy)
    binding = broker.__dict__.get("_gateway_stream_binding")
    if binding is None or binding.strategy is not strategy:
        raise RuntimeError("GATEWAY_STRATEGY_BINDING_UNAVAILABLE")
    broker._gateway_stream_check(binding)
    config = getattr(broker.store, "gateway_strategy_config", None)
    configured_currency = getattr(config, "strategy_finance_currency", None)
    if (
        type(configured_currency) is not str
        or not configured_currency
        or configured_currency != configured_currency.strip()
    ):
        raise RuntimeError("GATEWAY_STRATEGY_CURRENCY_REQUIRED")
    if currency is None:
        currency = configured_currency
    if currency != configured_currency:
        raise RuntimeError("GATEWAY_STRATEGY_CURRENCY_MISMATCH")
    try:
        result = binding.api.get_strategy_financial(
            binding.policy.route, currency, timeout_seconds=binding.timeout
        )
        observation = result.observation
        if (
            type(result) is not GatewayStrategyFinancialResult
            or result.outcome != "OBSERVED"
            or type(observation) is not GatewayStrategyFinancialObservation
            or observation.binding != binding.host._binding
            or observation.currency != currency
            or not binding.api.strategy_financial_is_current(
                binding.policy.route, observation, max_age_seconds=1.0
            )
        ):
            raise ValueError
        amount = getattr(observation, field)
        value = float(amount)
        if not math.isfinite(value) or Decimal(str(value)) != amount:
            raise ValueError
        return value
    except Exception:
        raise RuntimeError("GATEWAY_STRATEGY_" + field.upper() + "_UNAVAILABLE") from None


def execution_position_snapshot(broker, data):
    """Return the Broker's cached position without a provider refresh."""

    from backtrader.brokers.btapi_factor.coordination import execution_position_snapshot

    return execution_position_snapshot(broker, data)


def execution_order_snapshot(broker):
    """Return alive local orders without querying the Store or provider."""

    from backtrader.brokers.btapi_factor.coordination import execution_order_snapshot

    return execution_order_snapshot(broker)


def get_cached_report_state(broker):
    """Return the already-synchronized local account state without I/O.

    ``getcash``, ``getvalue``, and ``getposition`` may intentionally
    refresh their provider-side values.  Runtime observers use this method
    so a status snapshot cannot introduce an extra account request.
    """
    positions = dict(broker.positions)
    position_legs = {}
    if broker._is_dual_side_mode():
        for key in set(broker.long_positions) | set(broker.short_positions):
            positions[key] = broker._sync_net_position(key)
            position_legs[key] = {
                "long": broker.long_positions.get(key),
                "short": broker.short_positions.get(key),
            }
    return {
        "cash": broker._cash,
        "value": broker._value,
        "positions": positions,
        "position_legs": position_legs,
    }
