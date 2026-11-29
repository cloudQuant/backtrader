"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict

from ._store_helpers import (
    BtApiStoreError,

    _apply_reconcile_snapshot,
    _read_store_account_risk_snapshot,
    _safe_log,
    _verify_order_reconciliation,
    _verify_reconciliation_snapshot,
)

def evaluate_order_rules(
    store,
    order,
    *,
    market_instrument_key=None,
    current_position=None,
):
    """Delegate SDK-bound order-rule evaluation to the execution owner."""
    return store._execution_preflight.evaluate_order_rules(
        order,
        market_instrument_key=market_instrument_key,
        current_position=current_position,
    )

def verify_order_rules(store, order, decision) -> bool:
    """Verify an order-rule decision through the execution owner."""
    return store._execution_preflight.verify_order_rules(order, decision)

def evaluate_order_economics(store, order, rules_decision):
    """Delegate SDK-bound economics evaluation to the execution owner."""
    return store._execution_preflight.evaluate_order_economics(order, rules_decision)

def verify_order_economics(store, order, decision) -> bool:
    """Verify an economics decision through the execution owner."""
    return store._execution_preflight.verify_order_economics(order, decision)

def apply_reconcile_snapshot(store, snapshot: Mapping[str, Any]) -> None:
    """Apply a Store-bound reconciliation through the execution adapter."""
    return _apply_reconcile_snapshot(store, snapshot, error_type=BtApiStoreError)

def verify_reconciliation_snapshot(store, snapshot) -> bool:
    """Revalidate a queued account projection through the execution adapter."""
    return _verify_reconciliation_snapshot(store, snapshot)

def verify_order_reconciliation(store, correlation, response) -> bool:
    """Revalidate a queued order projection through the execution adapter."""
    return _verify_order_reconciliation(store, correlation, response)

def get_execution_summary(store):
    """Read the active session, or its stop snapshot without reconnecting."""
    if store._last_execution_summary is not None:
        source_summary = store._last_execution_summary
    else:
        api = store._ensure_api_ready()
        if not hasattr(api, "get_execution_summary"):
            raise BtApiStoreError("The provider does not expose execution audit counts")
        source_summary = api.get_execution_summary()
    # The public SDK boundary permits read-only Mapping implementations,
    # including nested diagnostic mappings.  Normalize mappings recursively
    # before copying so the local marker never mutates a provider object and
    # ``deepcopy`` never attempts to pickle a nested mapping proxy.
    summary = store._copy_execution_summary_value(source_summary)

    # A callback read queues account-risk refresh work on the Store worker.
    # It must not wait for that work or imply that the old snapshot remains
    # complete while the authoritative read is unsettled.  Publish the
    # local pending state as a separate field instead of mutating the SDK's
    # evidence-error shape; the broker converts it to a fail-closed risk
    # result for strategy callbacks.
    account_risk_refresh_pending = store._account_risk_state.refresh_pending
    if isinstance(summary, Mapping) and account_risk_refresh_pending:
        # The SDK may return a read-only Mapping.  The pending marker is
        # Store-local diagnostic state, so never mutate that provider object.
        summary = dict(summary)
        summary["account_risk_refresh_in_progress"] = True
    return summary

def _copy_execution_summary_value(value: Any) -> Any:
    """Copy a public summary while normalizing nested read-only mappings.

    Execution summaries are normalized SDK data, but the public boundary
    permits any ``Mapping`` implementation.  Preserve non-mapping leaves
    with ``deepcopy`` so this diagnostic read retains its historic values.
    """
    from bt_api_py.contract_mapping import copy_mapping_tree

    return copy_mapping_tree(value)

def _cache_account_risk_snapshot_before_shutdown(store) -> None:
    """Leave the generation cache intact without refreshing during shutdown.

    Account-risk reads can require several authenticated venue requests.
    Shutdown preserves an already published snapshot and deliberately
    leaves a missing cache empty; after an owned API is closed, a later
    risk read fails closed without a transport.
    """
    if not store._sdk_owned_api or store._api is None:
        return
    # A cache hit is already retained by the generation-bound state owner.
    # A miss is intentionally not filled here: shutdown must not start a
    # provider read whose duration can exceed its close deadline.
    return

def _cache_account_risk_snapshot(store, snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    """Publish one validated, redacted account-risk snapshot for callback reads."""
    return store._account_risk_state.cache_snapshot(snapshot, store._stream_generation)

def _cached_account_risk_unavailable(store) -> Dict[str, Any]:
    from bt_api_py.account_risk_state import unavailable_account_risk_snapshot

    routes = sorted(str(venue) for venue in store._sdk_exchanges)
    snapshot = unavailable_account_risk_snapshot(
        routes,
        configured_loss_limit=store._sdk_execution_config_value(
            "account_maximum_loss_bps"
        ),
        error_code="account_risk_cache_unavailable",
    )
    snapshot["blocked_reasons"] = ["account_risk_cache_unavailable"]
    return snapshot

def get_callback_account_risk_state(store) -> Dict[str, Any]:
    """Return a local risk snapshot and its refresh state without SDK I/O.

    The cached snapshot and refresh reservation are read and created under
    one lock.  This deliberately makes a callback conservative: if the
    worker completes immediately after that critical section, callers still
    observe ``refresh_pending`` for this read instead of accepting an older
    complete snapshot.  Queue dispatch happens after the lock is released
    and never calls an SDK method on the strategy callback thread.
    """

    return store._account_risk_state.callback_state(
        generation=store._stream_generation,
        required=bool(store.requires_account_risk),
        store_started=store._started,
        store_connected=store._connected,
        dispatch_refresh=store._dispatch_prepared_account_risk_refresh,
        unavailable_snapshot=store._cached_account_risk_unavailable,
    )

def get_cached_account_risk_snapshot(store) -> Dict[str, Any]:
    """Return callback-safe risk evidence and schedule refresh without network I/O."""

    return store.get_callback_account_risk_state()["snapshot"]

def get_account_risk_snapshot(store) -> Dict[str, Any]:
    """Return SDK-owned durable account-loss evidence or an explicit blocker.

    The Store deliberately does not synthesize a durable baseline or
    realised PnL from Backtrader's process-local cash/value fields.  A
    provider without the public SDK contract therefore returns a complete
    fail-closed shape with ``evidence_complete=False``.
    """
    cached = store._account_risk_state.cached_snapshot(store._stream_generation)
    if cached is not None and (store._started or store._api is None):
        return cached
    if store._sdk_mode:
        # A borrowed facade remains caller-owned after Store stop. Keep
        # risk reads local once its Store generation is retired, even if
        # the facade object itself is still present.
        borrowed_store_stopped = (
            not store._sdk_owned_api
            and not store._started
            and store._shutdown_state == "PASS"
        )
        if (
            borrowed_store_stopped
            or store._sdk_borrowed_event_lifecycle_error() is not None
        ):
            return store._cached_account_risk_unavailable()
        with store._sdk_api_activity() as admitted:
            if not admitted:
                return store._cached_account_risk_unavailable()
            return store._read_account_risk_snapshot(store._api)
    return store._read_account_risk_snapshot(store._api)

def initialize_account_risk_baseline(store) -> Dict[str, Any]:
    """Ask the SDK to initialize its baseline under its authoritative flatness gate."""
    if not store.requires_account_risk:
        raise BtApiStoreError("account_risk_not_required")
    snapshot = store._read_account_risk_snapshot(
        store._ensure_api_ready(), initialize_baseline=True
    )
    if (
        snapshot.get("evidence_complete") is not True
        or snapshot.get("durable") is not True
        or snapshot.get("trading_blocked") is not False
    ):
        raise BtApiStoreError("account_risk_baseline_not_proven")
    return snapshot

def get_reconcile_snapshot(store) -> Dict[str, Any]:
    """Keep startup fail-closed until SDK exposes the account risk proof it needs."""
    return store._incomplete_reconciliation_snapshot(
        "startup_account_risk_proof_unavailable"
    )

def _read_account_risk_snapshot(
    store, api: Any, *, initialize_baseline: bool = False
) -> Dict[str, Any]:
    """Delegate Store-bound risk fencing to the Backtrader bridge."""
    return _read_store_account_risk_snapshot(
        store, api, initialize_baseline=initialize_baseline,
        error_type=BtApiStoreError, safe_log=_safe_log,
    )
