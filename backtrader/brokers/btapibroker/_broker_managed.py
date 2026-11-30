"""Broker projections for explicitly attached managed-execution adapters.

The SDK/service session owns durable authorization and provider facts. This
module only projects validated results into the existing Backtrader order state;
UNKNOWN remains visible and is never converted into a direct-write fallback.
"""

from __future__ import annotations

import collections
from collections.abc import Mapping

from .service_execution_adapter import ServiceExecutionReadError


def _account_risk_snapshot_incomplete(snapshot, error_code):
    """Return a non-loss fail-closed view while retaining existing risk values."""
    from bt_api_py.account_risk_projection import incomplete_account_risk_projection

    return incomplete_account_risk_projection(snapshot, error_code)


def _accept_unknown_submission(broker, order, exc, error_code):
    """Keep an ambiguously submitted order alive under its original identity."""
    broker._abort_recovery_dispatch(order, "execution_recovery_dispatch_unknown")
    order.addinfo(
        execution_unknown=True,
        execution_unknown_from_cancel_only=False,
        error_code=error_code,
        error_msg="Remote submission outcome is unknown; reconcile the original client id",
    )
    remote_code = broker._safe_exception_code(exc, None)
    if remote_code:
        order.addinfo(remote_error_code=remote_code)
    broker.orders[order.ref] = order
    client_ref = broker._order_info_get(order, "client_order_id")
    if client_ref not in (None, ""):
        broker._remember_client_ref(order, client_ref)
    broker._begin_execution_reconciliation("unknown_order_submission")
    broker.notify(order)
    return order


def _is_risk_reducing_order(broker, order):
    """Return true only after Store-verified rules and economics prove a close."""
    return id(order) in broker._verified_risk_reducing_orders


def _apply_managed_submit_projection(broker, order, response):
    """Project a managed route's submit result (iteration 60 restoration).

    The managed adapter (``ServiceExecutionAdapter`` and the SDK typed
    client behind it) has already verified its typed result; it is not an
    SDK direct acknowledgement and is not re-verified as one. A definite
    rejection rejects the order; an UNKNOWN keeps it Submitted and marked
    ``execution_unknown`` (never accepted or filled); anything else accepts
    it, and a fill already in the record is applied through the ordinary
    update path exactly as ``refresh_managed_orders`` would.
    """
    if not isinstance(response, Mapping):
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            error_code="invalid_managed_execution_projection",
            error_msg="Managed execution projection is invalid; reconcile the original intent",
        )
        broker.orders[order.ref] = order
        broker.notify(order)
        return order
    unknown = (
        response.get("execution_unknown") is True
        or response.get("service_execution_state") == "UNKNOWN"
    )
    if response.get("status") == "rejected" and not unknown:
        broker._attach_remote_error_code(order, response)
        return broker._reject_order(
            order,
            str(response.get("error_code") or "managed_submit_rejected"),
            str(response.get("error_msg") or "The managed route rejected the order"),
        )
    for key in ("managed_intent_id", "service_execution_state", "service_record_revision"):
        value = response.get(key)
        if value is not None:
            order.addinfo(**{key: value})
    broker._bind_managed_external_order_id(order, response)
    unit = response.get("quantity_unit")
    if type(unit) is str and unit:
        # Fills of this order are bound to the typed route's unit.
        order.addinfo(quantity_unit=unit)
        broker._freeze_order_execution_contract(order, replace=True)
    broker._cache_order_identifiers(order, response)
    broker.orders[order.ref] = order
    if unknown:
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            error_code=str(response.get("error_code") or "managed_submit_unknown"),
            error_msg=str(
                response.get("error_msg")
                or "The managed submit outcome is unknown; reconcile the original intent"
            ),
        )
        broker.notify(order)
        return order
    order.accept(broker)
    broker.notify(order)
    if (
        response.get("filled") is not None or response.get("status") in {"canceled", "completed"}
    ) and response.get("managed_execution_replayed") is not True:
        broker._apply_managed_record(order, response)
        order.addinfo(
            service_refresh_applied=(
                response.get("service_execution_state"),
                response.get("service_record_revision"),
                response.get("status"),
                response.get("execution_unknown"),
                response.get("filled"),
                response.get("price"),
                response.get("avg_price"),
            )
        )
    return order


def refresh_managed_orders(broker, *, limit: int = 32):
    """Apply current durable service records to managed orders.

    Live managed orders go through the ordinary update path.  A managed order
    that already terminated locally is read too, but only while it still
    carries an uncertainty marker, and its record is projected through
    :meth:`apply_confirmed_terminal_observation`.

    The caller owns the schedule; this method performs one bounded pass and
    returns the framework order refs whose state was applied.  ``limit``
    bounds every adapter refresh attempt, including missing, replayed, or
    unchanged projections.  Live managed orders rotate fairly between
    passes so an unchanged early order cannot consume an unbounded pass or
    starve later orders.  Each application goes through the ordinary update
    path, and an unchanged durable revision is skipped so the same state is
    never booked twice.  A store or adapter without refresh support raises
    instead of silently doing nothing.
    Restored in iteration 60: the iteration-53 split had dropped it, so
    ``ServiceExecutionSession`` could not start its refresh loop
    (``BROKER_CANNOT_REFRESH``).
    """

    if type(limit) is not int or limit <= 0:
        raise ValueError("refresh limit must be a positive integer")
    if broker.store is None:
        raise ValueError("BtApiBroker requires a BtApiStore instance")
    refresh = getattr(broker.store, "refresh_managed_order_projection", None)
    if not callable(refresh):
        raise ValueError("store does not support managed order refresh")

    eligible_orders = []
    eligible_order_ids = set()
    for order in list(broker.orders.values()):
        if not broker._order_info_get(order, "managed_intent_id"):
            continue
        if not order.alive() and not broker._order_is_uncertain(order):
            continue
        order_id = id(order)
        if order_id not in eligible_order_ids:
            eligible_order_ids.add(order_id)
            eligible_orders.append(order)

    # Keep the current round-robin position while pruning orders that were
    # removed, became terminal, or stopped being managed between passes.
    # Identity keys avoid relying on framework-order equality semantics.
    eligible_by_id = {id(order): order for order in eligible_orders}
    queue = collections.deque()
    queued_order_ids = set()
    for order in getattr(broker, "_managed_refresh_order_queue", ()):
        order_id = id(order)
        if order_id in eligible_by_id and order_id not in queued_order_ids:
            queue.append(eligible_by_id[order_id])
            queued_order_ids.add(order_id)
    for order in eligible_orders:
        order_id = id(order)
        if order_id not in queued_order_ids:
            queue.append(order)
            queued_order_ids.add(order_id)
    broker._managed_refresh_order_queue = queue

    applied = []
    visits_remaining = len(queue)
    attempts = 0
    while visits_remaining and attempts < limit:
        order = queue.popleft()
        queue.append(order)
        visits_remaining -= 1

        # An update earlier in this pass, or another caller, may have made
        # this candidate terminal before its turn arrives; a terminal order
        # stays eligible only while its own fate remains unresolved.
        if not broker._order_info_get(order, "managed_intent_id"):
            continue
        if not order.alive() and not broker._order_is_uncertain(order):
            continue

        # Rotate before entering Store/adapter code. If refresh raises, the
        # following pass still begins with the next managed order.
        attempts += 1
        try:
            projection = refresh(order)
        except ServiceExecutionReadError as error:
            error.applied_refs = tuple(applied)
            order.addinfo(
                execution_unknown=True,
                execution_unknown_from_cancel_only=False,
                service_refresh_error_code=error.code,
                service_read_unavailable=True,
            )
            raise
        if not order.alive():
            # The strategy already saw this order terminate, so re-entering
            # the update path here would notify the same state a second time.
            if broker.apply_confirmed_terminal_observation(
                order, projection, source="managed_service_projection"
            ):
                applied.append(getattr(order, "ref", None))
            continue
        if not isinstance(projection, dict):
            continue

        # A successful durable read resolves the read failure even when
        # the service returns the same revision and the projection is
        # otherwise skipped below. A successful UNKNOWN or an unrecognized
        # never-seen record remains a business uncertainty and keeps
        # execution_unknown; a known record that disappeared raises above.
        service_read_unavailable = bool(
            broker._order_info_get(order, "service_read_unavailable", False)
        )
        if service_read_unavailable:
            order.addinfo(
                service_refresh_error_code=None,
                service_read_unavailable=False,
            )
            has_known_non_unknown_state = (
                projection.get("service_execution_state") not in (None, "UNKNOWN")
                and projection.get("execution_unknown") is not True
            )
            if has_known_non_unknown_state:
                order.addinfo(
                    execution_unknown=False,
                    execution_unknown_from_cancel_only=False,
                )
        if projection.get("managed_execution_replayed") is True:
            continue
        # A repeat projection of the same durable revision must not be
        # applied again: applying it would notify the strategy a second
        # time for a state it already saw.
        fingerprint = (
            projection.get("service_execution_state"),
            projection.get("service_record_revision"),
            projection.get("status"),
            projection.get("execution_unknown"),
            projection.get("filled"),
            projection.get("price"),
            projection.get("avg_price"),
        )
        if broker._order_info_get(order, "service_refresh_applied") == fingerprint:
            continue
        broker._bind_managed_external_order_id(order, projection)
        if broker._apply_managed_record(order, projection):
            order.addinfo(service_refresh_applied=fingerprint)
            applied.append(getattr(order, "ref", None))
            continue
        update = dict(projection)
        update.setdefault("bt_order_ref", getattr(order, "ref", None))
        update.setdefault("data_name", broker._position_key(order.data))
        update.setdefault("side", "buy" if order.isbuy() else "sell")
        broker._apply_order_update(update)
        order.addinfo(service_refresh_applied=fingerprint)
        applied.append(getattr(order, "ref", None))
    return tuple(applied)


def _bind_managed_external_order_id(broker, order, projection):
    """Record the provider order id a managed durable record evidences.

    The service projection names it ``external_order_id`` (not the direct
    SDK ``order_id`` envelope key), and the managed cancel needs it. The
    first evidenced id is kept; a record never rewrites a bound id.
    (Iteration 62, 62.08: it was never bound, so every managed cancel was
    refused with ``managed_cancel_provider_identity_missing``.)
    """
    if not isinstance(projection, Mapping):
        return
    external_id = projection.get("external_order_id")
    if type(external_id) is not str or not external_id:
        return
    if broker._order_info_get(order, "external_order_id") not in (None, ""):
        return
    order.addinfo(external_order_id=external_id)
    broker._orders_by_external_id[external_id] = order


def _apply_managed_cancel_projection(broker, order, response):
    """Project a managed route's cancel result (iteration 62, 62.08).

    The managed adapter has already verified its typed cancel result; it is
    not re-verified as a direct SDK cancel. A definite rejection leaves the
    order alive without an active cancel; an UNKNOWN (or an invalid
    projection) keeps the cancel intent active and the order marked
    ``execution_unknown``; an accepted request stays pending until the
    execution owner's durable order record reports the terminal state
    through ``refresh_managed_orders``. The order is never cancelled
    locally on the strength of the request alone.
    """
    if not isinstance(response, Mapping):
        response = {
            "execution_unknown": True,
            "error_code": "invalid_managed_cancel_projection",
        }
    unknown = (
        response.get("execution_unknown") is True
        or response.get("service_execution_cancel_state") == "UNKNOWN"
    )
    cancel_id = response.get("managed_cancel_intent_id")
    if isinstance(cancel_id, str) and cancel_id:
        order.addinfo(managed_cancel_intent_id=cancel_id)
    if response.get("status") == "rejected" and not unknown:
        order.addinfo(
            cancel_requested_remote=False,
            cancel_execution_unknown=False,
            cancel_intent_active=False,
            cancel_error_code=str(response.get("error_code") or "managed_cancel_rejected"),
            cancel_error_msg="The managed route rejected the cancellation.",
            **broker._cancel_rejection_unknown_clear_fields(order),
        )
        broker.notify(order)
        return order
    if unknown:
        broker._mark_cancel_execution_unknown(
            order,
            cancel_requested_remote=True,
            cancel_intent_active=True,
            cancel_error_code=str(response.get("error_code") or "cancel_execution_unknown"),
            cancel_error_msg="Remote cancellation outcome is unknown",
        )
        broker.orders[order.ref] = order
        broker.notify(order)
        if broker._uses_async_commands():
            broker._request_order_reconcile(order)
        return order
    order.addinfo(
        cancel_requested_remote=True,
        cancel_execution_unknown=False,
        cancel_intent_active=True,
    )
    broker.orders[order.ref] = order
    return order


def _apply_managed_record(broker, order, projection):
    """Project one durable managed-route record of a live order; ``True`` if handled.

    Only for a live managed route without the recovery journal (the
    recovery variant keeps its own receipts). The execution owner's
    durable record is the authority for its managed order's terminal target.
    A cumulative amount has no fill identities and therefore never creates
    a framework fill. Correlated individual fills must cover that target.
    """
    if (
        projection.get("kind") != "service_execution_record"
        or broker._uses_service_execution_recovery()
        or not bool(getattr(broker.store, "managed_execution_active", False))
        or projection.get("execution_unknown") is True
    ):
        return False
    status = projection.get("status")
    if broker._order_info_get(order, "managed_terminal_target") is not None and status not in {
        "canceled",
        "completed",
    }:
        # A later or replayed nonterminal view cannot revoke an observed
        # terminal target or clear its pending-fill fence.
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            error_code="managed_terminal_regressed",
        )
        broker._begin_execution_reconciliation("managed_terminal_regressed")
        broker.notify(order)
        broker._request_order_reconcile(order)
        return True
    if status in {"canceled", "completed"}:
        filled = broker._neutral_decimal(projection.get("filled"))
        expected_intent = broker._order_info_get(order, "managed_intent_id")
        intent = projection.get("managed_intent_id")
        provider_order_id = projection.get("external_order_id")
        bound_order_id = broker._order_info_get(order, "external_order_id")
        revision = projection.get("service_record_revision")
        price = broker._neutral_decimal(projection.get("avg_price") or projection.get("price"))
        fee = broker._neutral_decimal(projection.get("cumulative_commission"))
        currency = projection.get("fee_currency")
        target = {
            "status": status,
            "filled": projection.get("filled"),
            "average_price": projection.get("avg_price") or projection.get("price"),
            "cumulative_commission": projection.get("cumulative_commission"),
            "fee_currency": currency,
            "intent_id": intent,
            "provider_order_id": provider_order_id,
            "revision": revision,
        }
        prior = broker._order_info_get(order, "managed_terminal_target")
        if (
            isinstance(prior, Mapping)
            and type(prior.get("revision")) is int
            and type(revision) is int
        ):
            if revision < prior["revision"]:
                return True
            if revision == prior["revision"] and target != prior:
                order.addinfo(
                    execution_unknown=True,
                    execution_unknown_from_cancel_only=False,
                    error_code="managed_terminal_revision_conflict",
                )
                broker._begin_execution_reconciliation("managed_terminal_revision_conflict")
                broker.notify(order)
                broker._request_order_reconcile(order)
                return True
        order.addinfo(managed_terminal_target=target)
        total = broker._neutral_decimal(abs(float(order.size or 0.0)))
        complete = (
            projection.get("terminal_confirmed") is True
            and type(intent) is str
            and bool(intent)
            and intent == expected_intent
            and type(provider_order_id) is str
            and bool(provider_order_id)
            and provider_order_id == provider_order_id.strip()
            and bound_order_id in (None, provider_order_id)
            and type(revision) is int
            and revision >= 0
            and filled is not None
            and filled >= 0
            and total is not None
            and filled <= total
            and not (status == "canceled" and filled >= total and total > 0)
            and (
                filled == 0
                or (
                    price is not None
                    and price > 0
                    and (
                        currency is None
                        or (
                            type(currency) is str
                            and bool(currency)
                            and currency == currency.strip()
                            and fee is not None
                        )
                    )
                )
            )
        )
        if not complete:
            order.addinfo(
                execution_unknown=True,
                execution_unknown_from_cancel_only=False,
                execution_pending_trades=True,
                error_code="managed_terminal_evidence_incomplete",
            )
            broker._begin_execution_reconciliation("managed_terminal_evidence_incomplete")
            broker.notify(order)
            broker._request_order_reconcile(order)
            return True
        update = {
            "kind": "order",
            "status": status,
            "terminal_confirmed": True,
            "filled_quantity": projection.get("filled"),
            "average_price": projection.get("avg_price") or projection.get("price"),
            "cumulative_commission": projection.get("cumulative_commission"),
            "fee_currency": projection.get("fee_currency"),
            "bt_order_ref": getattr(order, "ref", None),
            "data_name": broker._position_key(order.data),
            "side": "buy" if order.isbuy() else "sell",
            "managed_intent_id": projection.get("managed_intent_id"),
            "quantity_unit": (broker._order_execution_contracts.get(order.ref) or {}).get(
                "quantity_unit"
            ),
        }
        result = broker._apply_order_update(update)
        if result == "pending_fills":
            broker._request_order_reconcile(order)
        return True
    if projection.get("filled") is not None:
        # Aggregate snapshots report progress, not individual executions.
        update = dict(projection)
        update.update(
            bt_order_ref=getattr(order, "ref", None), data_name=broker._position_key(order.data)
        )
        broker._apply_order_update(update)
        return True
    if status in {"rejected", "canceled", "expired"}:
        update = dict(projection)
        update.update(
            terminal_confirmed=True,
            filled_quantity=format(abs(float(order.executed.size or 0.0)), "f"),
            bt_order_ref=getattr(order, "ref", None),
            data_name=broker._position_key(order.data),
            side="buy" if order.isbuy() else "sell",
        )
        broker._apply_order_update(update)
        return True
    return False


def apply_confirmed_terminal_observation(broker, order, observation, *, source=None):
    """Resolve uncertainty markers from a late provider-confirmed terminal fact.

    The ordinary update path only projects orders the Broker still treats as
    live, so a confirmation that arrives after the framework order reached its
    local terminal state used to be dropped and left ``execution_unknown``
    stale on ``order.info``.  This projection is deliberately narrower: it
    writes the two uncertainty markers and the confirming origin, never a
    status transition, a fill or a second strategy notification.
    """
    if order is None:
        return False
    if not broker._order_is_uncertain(order):
        return False
    if bool(broker._order_info_get(order, "ledger_mismatch", False)):
        return False
    from bt_api_py.broker_event_envelope import confirmed_terminal_observation_status

    status = confirmed_terminal_observation_status(observation)
    if status is None:
        return False
    order.addinfo(
        execution_unknown=False,
        execution_unknown_from_cancel_only=False,
        cancel_execution_unknown=False,
        confirmation_source=str(source or "provider_terminal_observation"),
        confirmed_terminal_status=status,
    )
    return True
