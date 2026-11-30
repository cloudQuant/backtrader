"""Broker service-recovery control and startup validation projections.

The injected recovery owner retains durable evidence and completion authority.
These functions preserve the existing Broker fencing and failure mapping; no
recovery token is inferred from an order or an unavailable provider result.
"""

from __future__ import annotations

from copy import deepcopy

from ...position import normalize_position_mode
from ._broker_logging import _safe_log


def _validate_execution_recovery_startup(broker, remote_open_orders):
    """Bind hydrated broker state to the SDK-owned recovery plan."""

    recovery = broker._execution_recovery
    getter = getattr(broker.store, "get_execution_recovery_snapshot", None)
    current = getter() if callable(getter) else None
    if not isinstance(recovery, dict) or current != recovery:
        raise ValueError("SDK recovery plan is missing or changed before broker startup")
    if not bool(getattr(broker.store, "execution_recovery_armed", False)):
        raise ValueError("SDK recovery-only execution lease is not armed")
    if (
        recovery.get("status") != "RECOVERABLE"
        or recovery.get("can_arm_recovery") is not True
        or type(recovery.get("allowed_closes")) is not list
        or not recovery.get("allowed_closes")
        or recovery.get("allowed_cancels") != []
    ):
        raise ValueError("SDK recovery plan is not ready for position closure")
    if remote_open_orders:
        raise ValueError("SDK recovery closure requires canceled remote orders")

    instrument = str(recovery.get("instrument") or "").upper().split(".")[-1]
    long_lots = 0
    short_lots = 0
    for key, position in broker.long_positions.items():
        quantity = abs(float(position.size or 0.0))
        if quantity and str(key).upper().split(".")[-1] != instrument:
            raise ValueError("SDK recovery broker position is outside the proven instrument")
        long_lots += quantity
    for key, position in broker.short_positions.items():
        quantity = abs(float(position.size or 0.0))
        if quantity and str(key).upper().split(".")[-1] != instrument:
            raise ValueError("SDK recovery broker position is outside the proven instrument")
        short_lots += quantity
    owned = recovery.get("owned_position") or {}
    expected_long = int(owned.get("long_today", -1)) + int(owned.get("long_yesterday", -1))
    expected_short = int(owned.get("short_today", -1)) + int(owned.get("short_yesterday", -1))
    if (
        not float(long_lots).is_integer()
        or not float(short_lots).is_integer()
        or int(long_lots) != expected_long
        or int(short_lots) != expected_short
    ):
        raise ValueError("SDK recovery broker position differs from the owned position")
    if long_lots and short_lots:
        raise ValueError("SDK recovery does not support simultaneous long and short legs")
    return deepcopy(recovery)


def get_execution_recovery(broker):
    """Return the SDK-validated recovery plan bound at broker startup."""

    return deepcopy(broker._execution_recovery)


def abort_execution_recovery(broker, reason="execution_recovery_aborted"):
    """Revoke the current recovery lease once and keep routing read-only."""

    broker._trading_enabled = False
    broker._strategy_paused = True
    broker._execution_recovery_close_attempted = True
    if broker._execution_recovery_aborted:
        return deepcopy(broker._execution_recovery_abort_result)
    abort = getattr(broker.store, "abort_execution_recovery", None)
    if not callable(abort):
        raise ValueError("SDK execution recovery abort capability is unavailable")
    result = abort(str(reason or "execution_recovery_aborted"))
    if not isinstance(result, dict) or not (
        result.get("aborted") is True
        and result.get("market_data_only") is True
        and result.get("recovery_only") is False
    ):
        raise ValueError("SDK execution recovery abort was not proven")
    broker._execution_recovery_aborted = True
    broker._execution_recovery_abort_result = deepcopy(result)
    return deepcopy(result)


def _abort_recovery_dispatch(broker, order, reason):
    if broker._execution_recovery is None:
        return
    try:
        broker.abort_execution_recovery(reason)
    except Exception as exc:
        _safe_log("warning", "btapibroker:606 fallback on Exception")
        broker._sanitize_exception(exc)
        broker._emit_runtime_event(
            "execution_recovery_abort_failed",
            level="ERROR",
            error_code=broker._safe_exception_code(exc, "execution_recovery_abort_failed"),
        )


def complete_execution_recovery(broker, *, recovery_token_sha256):
    """Delegate final two-round recovery reconciliation to the SDK."""

    if broker._is_market_data_only():
        raise ValueError("execution recovery is unavailable for a market_data_only broker")

    recovery = broker._execution_recovery
    if not isinstance(recovery, dict) or (
        recovery.get("recovery_token_sha256") != recovery_token_sha256
    ):
        raise ValueError("Execution recovery token does not match the broker plan")
    complete = getattr(broker.store, "complete_execution_recovery", None)
    if not callable(complete):
        raise ValueError("SDK execution recovery completion capability is unavailable")
    result = complete(recovery_token_sha256=recovery_token_sha256)
    if not isinstance(result, dict) or result.get("completed") is not True:
        raise ValueError("SDK execution recovery completion was not proven")
    with broker._execution_recovery_completion_lock:
        broker._last_execution_recovery_completion = {
            "completed": True,
            "status": "completed",
            "error_code": None,
        }
    return deepcopy(result)


def _reject_execution_recovery_completion(broker, error_code):
    with broker._execution_recovery_completion_lock:
        broker._execution_recovery_completion_pending = False
        broker._execution_recovery_completion_receipt = None
        broker._execution_recovery_completion_callbacks.clear()
    try:
        broker.abort_execution_recovery(error_code)
    except Exception as exc:
        _safe_log("warning", "btapibroker:646 fallback on Exception")
        broker._sanitize_exception(exc)
    return {"queued": False, "error_code": error_code}


def request_execution_recovery_completion(broker, callback, *, recovery_token_sha256):
    """Queue SDK-owned recovery completion and notify on the Cerebro thread."""
    if broker._is_market_data_only():
        return {"queued": False, "error_code": "market_data_only"}
    with broker._execution_recovery_completion_lock:
        if not callable(callback):
            return broker._reject_execution_recovery_completion("recovery_callback_not_callable")
        recovery = broker._execution_recovery
        if not isinstance(recovery, dict) or (
            recovery.get("recovery_token_sha256") != recovery_token_sha256
        ):
            return broker._reject_execution_recovery_completion("recovery_token_mismatch")
        if callback not in broker._execution_recovery_completion_callbacks:
            broker._execution_recovery_completion_callbacks.append(callback)
        if broker._execution_recovery_completion_pending:
            return deepcopy(
                broker._execution_recovery_completion_receipt
                or {"queued": True, "status": "already_pending"}
            )
        enqueue = getattr(broker.store, "enqueue_execution_recovery_completion", None)
        if not callable(enqueue):
            return broker._reject_execution_recovery_completion("recovery_completion_unavailable")
        try:
            receipt = enqueue(recovery_token_sha256=recovery_token_sha256)
        except Exception as exc:
            _safe_log("warning", "btapibroker:674 fallback on Exception")
            broker._sanitize_exception(exc)
            return broker._reject_execution_recovery_completion(
                broker._safe_exception_code(exc, "recovery_completion_failed")
            )
        broker._execution_recovery_completion_pending = bool(
            isinstance(receipt, dict) and receipt.get("queued") is True
        )
        if not broker._execution_recovery_completion_pending:
            return broker._reject_execution_recovery_completion(
                str(receipt.get("error_code") or "recovery_completion_not_queued")
                if isinstance(receipt, dict)
                else "recovery_completion_not_queued"
            )
        broker._execution_recovery_completion_receipt = deepcopy(receipt)
        return deepcopy(broker._redact_runtime_value(receipt))


def _run_sdk_preflight(broker):
    """Prove account permission, routed position mode, and order readiness."""
    routes_method = getattr(broker.store, "get_symbol_routes", None)
    routes = (
        routes_method()
        if callable(routes_method)
        else dict(getattr(broker.store, "_sdk_routes", {}) or {})
    )
    if not routes:
        raise ValueError("SDK trading preflight requires at least one symbol route")
    expected_mode = normalize_position_mode(broker.get_param("position_mode"))
    readiness = {}
    for symbol, venue in routes.items():
        account = broker.store.get_account_config(symbol)
        if not isinstance(account, dict):
            raise ValueError(f"Account configuration is not proven for {venue!r}")
        if account.get("can_trade") is not True:
            raise ValueError(f"API trading permission is not proven for {venue!r}")
        raw_mode = account.get("position_mode")
        if raw_mode in (None, ""):
            raise ValueError(f"Account position mode is not proven for {venue!r}")
        try:
            actual_mode = normalize_position_mode(raw_mode)
        except Exception as exc:
            _safe_log("error", "btapibroker:715 re-raising Exception")
            raise ValueError(f"Account position mode is not proven for {venue!r}") from exc
        if actual_mode != expected_mode:
            raise ValueError(
                f"Account {venue!r} uses position mode={actual_mode!r}; "
                f"expected {expected_mode!r}"
            )

        quantity = 1
        snapshot = broker.store.get_trading_readiness(
            symbol,
            quantity,
            expected_position_mode=expected_mode,
            # The Store resolves an omitted id through the SDK's durable
            # authenticated ledger identity.  A venue name is not an
            # account id and must never be invented as one.
            account_id=(
                str(account["account_id"]) if account.get("account_id") not in (None, "") else None
            ),
        )
        if not isinstance(snapshot, dict):
            raise ValueError(f"Order readiness is not proven for {venue!r}")
        reasons = snapshot.get("reasons")
        if not isinstance(reasons, list):
            raise ValueError(f"Order readiness reasons are invalid for {venue!r}")
        returned_mode = snapshot.get("position_mode")
        if returned_mode not in (None, ""):
            try:
                readiness_mode = normalize_position_mode(returned_mode)
            except Exception as exc:
                _safe_log("error", "btapibroker:755 re-raising Exception")
                raise ValueError(f"Order readiness mode is invalid for {venue!r}") from exc
            if readiness_mode != expected_mode:
                raise ValueError(f"Order readiness position mode mismatches for {venue!r}")
        if snapshot.get("ready") is not True or snapshot.get("definite_failure") is True:
            reason = ",".join(str(item) for item in reasons) or "readiness_not_proven"
            raise ValueError(f"Order readiness failed for {venue!r}: {reason}")
        readiness[symbol] = {"venue": venue, "account": account, "readiness": snapshot}
    broker._sdk_readiness = readiness
