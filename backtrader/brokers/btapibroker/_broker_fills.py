"""Broker-side fill/position notifications and local order correlation.

The SDK owns neutral event decoding and verified identities. This module keeps
Backtrader Order/Position mutation, notification, fee attribution and the
existing UNKNOWN/fail-closed behavior on the caller's Broker instance.
"""

from __future__ import annotations

import collections
import math
import weakref
from collections.abc import MutableMapping
from decimal import Decimal
from typing import Any

from ...position import normalize_position_side
from ._broker_logging import _safe_log

_MAX_APPLIED_FILL_FEES = 100_000


class _BoundedAppliedFillFees(MutableMapping):
    """Bounded LRU map of applied fill fees without holding strong refs to Orders.

    Values follow the 5-tuple ``(order, quantity, price, booked, currency)``
    contract. Weak-referenceable ``order`` objects are stored via
    ``weakref.ref`` so completed/discarded ``Order`` instances can be garbage
    collected while preserving exact lookup semantics for live orders.
    """

    __slots__ = ("_entries", "maxsize")

    def __init__(self, *, maxsize: int = _MAX_APPLIED_FILL_FEES) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int) or maxsize < 1:
            raise ValueError("maxsize must be a positive int")
        self.maxsize = maxsize
        self._entries: "collections.OrderedDict[Any, tuple]" = collections.OrderedDict()

    def _prune_dead(self) -> None:
        dead = [
            key
            for key, (order_ref, is_weak, _qty, _price, _booked, _currency) in self._entries.items()
            if is_weak and order_ref() is None
        ]
        for key in dead:
            self._entries.pop(key, None)

    def __getitem__(self, key: Any):
        entry = self._entries[key]
        order_ref, is_weak, quantity, price, booked, currency = entry
        order = order_ref() if is_weak else order_ref
        if is_weak and order is None:
            self._entries.pop(key, None)
            raise KeyError(key)
        return (order, quantity, price, booked, currency)

    def __setitem__(self, key: Any, value) -> None:
        order, quantity, price, booked, currency = value
        try:
            order_ref = weakref.ref(order)
            is_weak = True
        except TypeError:
            order_ref = order
            is_weak = False
        self._entries[key] = (order_ref, is_weak, quantity, price, booked, currency)
        self._entries.move_to_end(key)
        if len(self._entries) > self.maxsize:
            self._prune_dead()
            while len(self._entries) > self.maxsize:
                self._entries.popitem(last=False)

    def __delitem__(self, key: Any) -> None:
        del self._entries[key]

    def __iter__(self):
        self._prune_dead()
        return iter(list(self._entries))

    def __len__(self) -> int:
        self._prune_dead()
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()


def _apply_trade_terminal_status(broker, order, update, status):
    """Apply a terminal order state only after its reported fills are accounted for."""
    expected = broker._neutral_decimal(update.get("filled_quantity"))
    total = broker._neutral_decimal(abs(float(order.size or 0.0)))
    executed = broker._neutral_decimal(abs(float(order.executed.size or 0.0)))
    if (
        update.get("terminal_confirmed") is not True
        or expected is None
        or expected < 0
        or total is None
        or executed is None
        or expected > total + Decimal("0.000000000001")
        or (status == "completed" and abs(expected - total) > Decimal("0.000000000001"))
        or expected < executed - Decimal("0.000000000001")
    ):
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            error_code="terminal_order_observation_unproven",
        )
        broker.notify(order)
        broker._request_order_reconcile(order)
        return "unknown"

    if status == "rejected":
        if expected != 0 or executed != 0:
            order.addinfo(
                execution_unknown=True,
                execution_unknown_from_cancel_only=False,
                error_code="rejected_order_has_fills",
            )
            broker.notify(order)
            broker._request_order_reconcile(order)
            return "unknown"
        broker._attach_remote_error_code(order, update)
        order.addinfo(error_code="remote_reject")
        order.reject(broker)
        broker._clear_order_mappings(order)
        broker.notify(order)
        return "terminal"

    order.addinfo(
        remote_terminal_status=status,
        remote_terminal_filled=format(expected, "f"),
    )
    broker._set_status_after_fill(order)
    broker.notify(order)
    if not order.alive():
        return "terminal"
    return "pending_fills"


def _normalize_remote_order_status(status):
    """Accept only the SDK facade's canonical order-state vocabulary."""
    from bt_api_py.broker_event_envelope import canonical_broker_order_status

    return canonical_broker_order_status(status)


def _apply_trade_from_order_update(broker, order, update, *, managed_route=False):
    """Apply a service cumulative checkpoint (recovery, or a live managed route)."""
    if update.get("execution_source") != "cumulative":
        return "ignored"
    if not managed_route and (
        not broker._uses_service_execution_recovery()
        or not bool(broker._order_info_get(order, "service_execution_recovery_managed", False))
    ):
        return "ignored"
    if bool(broker._order_info_get(order, "ledger_mismatch", False)):
        return "quarantined"

    filled_value = update.get("filled_quantity")
    try:
        cumulative_filled = float(filled_value)
        already_filled = abs(float(order.executed.size or 0.0))
    except (TypeError, ValueError):
        return "ignored"
    if not math.isfinite(cumulative_filled) or cumulative_filled <= 0:
        return "ignored"
    incremental_fill = cumulative_filled - already_filled
    if incremental_fill < -1e-12:
        return "ignored"

    if incremental_fill <= 1e-12:
        # Same cumulative quantity: at most a late fee (F5). It is applied
        # as a fee-only correction (no fill is fabricated); an unusable,
        # lower or foreign-currency fee keeps the recovery fence.
        fee = update.get("cumulative_commission")
        if fee not in (None, ""):
            outcome = broker._apply_fee_only_correction(order, fee, update.get("fee_currency"))
            if outcome == "corrected":
                broker.notify(order)  # also books the fee in the strategy ledger
        try:
            previous_average = float(update.get("average_price"))
        except (TypeError, ValueError, OverflowError):
            return "ignored"
        if not math.isfinite(previous_average) or previous_average <= 0:
            return "ignored"
        broker._set_status_after_fill(order)
        return "ignored"

    average_price = update.get("average_price")
    try:
        average_price = float(average_price)
    except (TypeError, ValueError):
        return "ignored"
    if not math.isfinite(average_price) or average_price <= 0:
        return "ignored"
    currency = update.get("fee_currency")
    fee_known = update.get("cumulative_commission") not in (None, "") and (
        type(currency) is str and bool(currency)
    )
    if not fee_known and not managed_route:
        return "ignored"
    fee_fields = {}
    if fee_known:
        try:
            cumulative_commission = float(update["cumulative_commission"])
            prior_commission = float(order.executed.comm or 0.0)
        except (TypeError, ValueError):
            return "ignored"
        if not math.isfinite(cumulative_commission) or not math.isfinite(prior_commission):
            return "ignored"
        fee_fields = {
            "fee": cumulative_commission - prior_commission,
            "fee_currency": currency,
            "fee_unit": "currency",
        }
    else:
        # A managed record without a fee currency (the SDK service order
        # record carries none): the fill is a recorded fact, its fee is
        # unknown - booked without a fee, never as zero.
        order.addinfo(managed_commission_currency_unavailable=True)

    incremental_price = (
        cumulative_filled * average_price - already_filled * float(order.executed.price or 0.0)
    ) / incremental_fill
    if not math.isfinite(incremental_price) or incremental_price <= 0:
        return "ignored"
    trade_update = dict(update)
    for name in ("fee", "fee_currency", "fee_unit", "cumulative_commission"):
        trade_update.pop(name, None)
    trade_update.update(
        kind="trade",
        quantity=incremental_fill,
        price=incremental_price,
        **fee_fields,
    )
    trade_update.setdefault("side", "buy" if order.isbuy() else "sell")
    result = broker._apply_trade_update(
        trade_update, defer_unmatched=False, from_cumulative_status=True
    )
    if result == "applied":
        broker._set_status_after_fill(order)
    return result


def _apply_trade_update(
    broker,
    update,
    *,
    defer_unmatched=True,
    from_cumulative_status=False,
    position_override=None,
):
    """Project a Store-normalized execution event into Backtrader state."""
    return broker._apply_trade_update_impl(
        update,
        defer_unmatched=defer_unmatched,
        from_cumulative_status=from_cumulative_status,
        position_override=position_override,
    )


def _remember_applied_fill(broker, trade_key, order, quantity, price, update):
    """Keep the fee booked for one applied fill, to recognise a late correction.

    With notification recovery bound the fill is also indexed durably
    with the order's next journaled notification, so a correction that
    reaches a restarted process is still recognised.
    """
    fills = broker.__dict__.setdefault(
        "_applied_fill_fees", _BoundedAppliedFillFees(maxsize=_MAX_APPLIED_FILL_FEES)
    )
    amount, _error = broker._normalized_commission(update)
    currency = broker._extract_update_value(update, "fee_currency")
    booked = None if amount is None else Decimal(str(amount))
    currency = currency if type(currency) is str and currency else None
    fills[trade_key] = (order, quantity, price, booked, currency)
    broker._stash_durable_fill(trade_key, order, quantity, price, booked, currency, update)


def _apply_repeated_fill_fee(broker, trade_key, update):
    """Handle a fill id seen before: at most a fee-only correction.

    Contract: the provider re-reports an applied fill (same fill id, same
    quantity and price) with its corrected fee for that fill. A higher fee
    in the same currency is a fee-only correction of the difference
    (``_book_fee_correction``: order commission, ledger fee totals, then
    the Strategy's Trade and ``notify_fee_correction``); no fill is
    created. The same fee is an idempotent duplicate (``"ignored"``). A
    lower fee, another currency, or a fee for a fill booked without one
    cannot be projected: the order is marked ``PNL_INCOMPLETE`` and new
    openings and trading are fenced (``"fee_fenced"``). A different
    quantity or price, or a fill without a fee, stays an ignored duplicate.
    """
    if trade_key in broker._quarantined_trade_ids:
        return "ignored"
    record = (broker.__dict__.get("_applied_fill_fees") or {}).get(trade_key)
    if record is None:
        durable = broker._apply_durable_fill_fee(trade_key, update)
        return durable if durable is not None else "ignored"
    order, quantity, price, booked, booked_currency = record
    amount, error = broker._normalized_commission(update)
    if amount is None:
        return "ignored"
    if (
        broker._neutral_decimal(broker._extract_update_value(update, "quantity"), positive=True)
        != quantity
        or broker._neutral_decimal(broker._extract_update_value(update, "price"), positive=True)
        != price
    ):
        return "ignored"
    reported = Decimal(str(amount))
    currency = broker._extract_update_value(update, "fee_currency")
    if booked is not None and reported == booked and currency == booked_currency:
        return "ignored"
    if booked is None or currency != booked_currency or reported < booked:
        order.addinfo(
            execution_commission_unavailable=True,
            execution_pnl_unavailable=True,
            pnl_status="PNL_INCOMPLETE",
            fee_correction_error=(
                "fee_regressed"
                if booked is not None and currency == booked_currency
                else "fee_currency_or_basis_mismatch"
            ),
        )
        broker._trading_enabled = False
        freeze = getattr(broker.store, "freeze_openings", None)
        if callable(freeze):
            freeze("fill_fee_correction_unprojectable")
        broker.notify(order)
        return "fee_fenced"
    if broker._order_info_get(order, "execution_commission_unavailable", False):
        # The correction is denominated in the native fee currency. It can
        # update that currency's evidence but not the account scalar or Trade
        # economics without an independently proved conversion.
        broker._record_provider_fee(order, update, reported - booked)
        broker.__dict__["_applied_fill_fees"][trade_key] = (
            order,
            quantity,
            price,
            reported,
            currency,
        )
        broker._stash_durable_fill(trade_key, order, quantity, price, reported, currency, update)
        broker.notify(order)
        return "fee_corrected"
    broker._book_fee_correction(order, reported - booked, reported, currency)
    broker.__dict__["_applied_fill_fees"][trade_key] = (order, quantity, price, reported, currency)
    broker._stash_durable_fill(trade_key, order, quantity, price, reported, currency, update)
    broker.notify(order)
    return "fee_corrected"


def _record_provider_fee(broker, order, update, amount):
    """Keep the provider-reported cumulative fee of ``order`` per currency.

    The strategy ledger books fees by (intent, currency) from these totals
    (acceptance report F4); a fee without an explicit currency is not kept.
    """
    currency = broker._extract_update_value(update, "fee_currency")
    if type(currency) is not str or not currency:
        return
    totals = dict(broker._order_info_get(order, "provider_fee_totals") or {})
    prior = Decimal(totals.get(currency, "0"))
    totals[currency] = str(prior + Decimal(str(amount)))
    order.addinfo(provider_fee_totals=totals)


def _block_trade_identity_mismatch(broker, order, update, error_code, error_msg):
    """Reject a fill whose explicit remote identity conflicts with its local intent."""
    order.addinfo(
        execution_unknown=True,
        execution_unknown_from_cancel_only=False,
        ledger_mismatch=True,
        error_code=error_code,
        error_msg=error_msg,
    )
    broker._position_audit_blocked = True
    broker._position_audit_error = error_code
    trade_key = broker._trade_dedupe_key(update, order=order)
    if trade_key:
        broker._quarantined_trade_ids.add(trade_key)
        broker._seen_trade_ids.add(trade_key)
    latch_evidence_loss = getattr(broker.store, "latch_execution_evidence_loss", None)
    if callable(latch_evidence_loss):
        latch_evidence_loss(error_code)
    else:
        freeze_openings = getattr(broker.store, "freeze_openings", None)
        if callable(freeze_openings):
            freeze_openings(error_code)
    broker._request_order_reconcile(order)
    broker.request_reconcile()
    broker._emit_runtime_event(
        "trade_update_identity_mismatch",
        level="ERROR",
        order_ref=getattr(order, "ref", None),
        error_code=error_code,
        error_msg=error_msg,
        status=order.getstatusname(),
        details=broker._trade_update_details(update, order),
    )
    broker.notify(order)
    return "mismatch"


def _apply_dual_side_trade_update(broker, order, update, fill_qty, fill_price):
    """Project a neutral fill into the configured long/short BT position book."""
    isbuy = broker._trade_update_is_buy(update, order)
    position_side = normalize_position_side(broker._order_info_get(order, "position_side"))
    if position_side not in {"long", "short"}:
        return broker._block_trade_identity_mismatch(
            order,
            update,
            "fill_position_side_unavailable",
            "A dual-side order has no bound Backtrader position side",
        )
    offset = broker._order_info_get(order, "offset")
    exec_size = fill_qty if isbuy else -fill_qty

    leg_position = broker._get_leg_position(order.data, position_side)
    signed_position = broker._make_signed_position(position_side, leg_position)
    pprice_orig = signed_position.price
    psize, pprice, opened, closed = signed_position.update(
        exec_size,
        fill_price,
        dt=broker._execution_datetime(update),
    )

    comminfo = order.comminfo or broker.getcommissioninfo(order.data)
    actual_commission, commission_error = broker._normalized_commission(update)
    allow_local_estimate = not (
        bool(getattr(broker.store, "_sdk_mode", False))
        or broker._uses_async_commands()
        or broker.__dict__.get("_gateway_stream_binding") is not None
    )
    # Keywords: the helper takes (opened_qty, closed_qty); a positional
    # (closed, opened) call booked an opening fill's fee as closed (F5).
    closed_commission, opened_commission = broker._execution_commissions(
        comminfo,
        fill_price,
        opened_qty=abs(opened),
        closed_qty=abs(closed),
        # The native fee is retained per currency below. Until an account
        # conversion is proved, zero here is only the framework's arithmetic
        # placeholder and is explicitly marked unavailable on the order.
        actual_commission=actual_commission if allow_local_estimate else None,
        allow_local_estimate=allow_local_estimate,
    )
    closed_value = broker._execution_value(comminfo, closed, pprice_orig or fill_price)
    opened_value = broker._execution_value(comminfo, opened, fill_price)
    pnl = comminfo.profitandloss(-closed, pprice_orig, fill_price) if closed else 0.0

    broker._apply_signed_position(position_side, leg_position, signed_position)
    broker._sync_net_position(order.data)
    if not allow_local_estimate:
        order.addinfo(
            commission_source="sdk" if actual_commission is not None else "unavailable",
            actual_commission_known=actual_commission is not None,
            commission_error=(
                "fee_currency_not_account_bound"
                if actual_commission is not None
                else commission_error or "sdk_fee_unavailable"
            ),
            pnl_status="PNL_INCOMPLETE",
            execution_commission_unavailable=True,
            execution_pnl_unavailable=True,
            observed_fee_amount=broker._extract_update_value(update, "fee"),
            observed_fee_currency=broker._extract_update_value(update, "fee_currency"),
            observed_fee_unit=broker._extract_update_value(update, "fee_unit"),
        )
    elif actual_commission is not None:
        order.addinfo(
            commission_source="sdk",
            actual_commission_known=True,
            pnl_status="COMPLETE",
        )
    else:
        order.addinfo(
            commission_source="backtrader_comminfo",
            actual_commission_known=False,
        )

    order.execute(
        dt=broker._order_execution_dt(order),
        size=exec_size,
        price=fill_price,
        closed=closed,
        closedvalue=closed_value,
        closedcomm=closed_commission,
        opened=opened,
        openedvalue=opened_value,
        openedcomm=opened_commission,
        margin=0.0,
        pnl=pnl,
        psize=psize,
        pprice=pprice,
    )
    if actual_commission is not None:
        broker._record_provider_fee(order, update, actual_commission)

    order.addinfo(position_side=position_side)
    if offset is not None:
        order.addinfo(offset=offset)
    broker._cache_order_identifiers(order, update)
    broker._set_status_after_fill(order)
    broker.notify(order)
    return "applied"


def _apply_error_update(broker, update):
    """Apply a normalized remote error update to a tracked order when possible."""
    order = broker._lookup_order(update)
    if order is None or not order.alive():
        return

    broker._cache_order_identifiers(order, update)
    error_code = str(broker._redact_runtime_value(update.get("error_code") or "remote_error"))
    error_msg = str(
        broker._redact_runtime_value(update.get("error_msg") or update.get("status_msg") or "")
    )
    order.addinfo(error_code=error_code, error_msg=error_msg)
    if order.status != order.Rejected:
        order.reject(broker)
        broker._clear_order_mappings(order)
        broker.notify(order)


def _clear_order_mappings(broker, order):
    """Drop cached identifier mappings once an order reaches a terminal state."""
    broker._verified_risk_reducing_orders.discard(id(order))
    broker._order_execution_contracts.pop(getattr(order, "ref", None), None)
    for key, mapped_order in list(broker._orders_by_external_id.items()):
        if mapped_order is order:
            broker._orders_by_external_id.pop(key, None)
    for key, mapped_order in list(broker._orders_by_client_ref.items()):
        if mapped_order is order:
            broker._orders_by_client_ref.pop(key, None)
    broker._order_correlations.pop(getattr(order, "ref", None), None)


def _client_ref_scope(broker, *, order=None, update=None):
    """Return the venue scope used by SDK client-order identifiers."""
    if isinstance(update, dict):
        scope = broker._extract_update_value(
            update,
            "exchange_name",
            "venue",
        )
        if scope not in (None, ""):
            return str(scope)
    if order is None or not bool(getattr(broker.store, "_sdk_mode", False)):
        return None
    resolver = getattr(broker.store, "get_market_instrument_key", None)
    if not callable(resolver):
        return None
    try:
        instrument = resolver(broker._position_key(order.data))
        venue = broker._neutral_record_value(instrument, "venue")
        return venue if type(venue) is str and venue else None
    except Exception:
        _safe_log("warning", "btapibroker:7646 fallback on Exception")
        return None


def _remember_client_ref(broker, order, order_ref, update=None):
    """Index SDK references by venue while preserving legacy raw aliases."""
    reference = str(order_ref)
    scope = broker._client_ref_scope(order=order, update=update)
    key = (scope, reference) if scope is not None else reference
    broker._orders_by_client_ref[key] = order


def _order_for_client_ref(broker, order_ref, update=None):
    """Resolve a client id only when its venue binding is unambiguous."""
    reference = str(order_ref)
    scope = broker._client_ref_scope(update=update)
    sdk_mode = bool(getattr(broker.store, "_sdk_mode", False))
    if sdk_mode and scope is not None:
        return broker._orders_by_client_ref.get((scope, reference))
    if not sdk_mode and scope is not None:
        order = broker._orders_by_client_ref.get((scope, reference))
        if order is not None:
            return order
    raw = broker._orders_by_client_ref.get(reference)
    if raw is not None and not sdk_mode:
        return raw
    matches = {
        id(mapped): mapped
        for key, mapped in broker._orders_by_client_ref.items()
        if isinstance(key, tuple) and len(key) == 2 and key[1] == reference
    }
    if scope is None and len(matches) == 1:
        return next(iter(matches.values()))
    return None


def _lookup_order(broker, update):
    """Resolve a local order object from normalized broker update identifiers."""
    # SDK events have already been correlated by BtApiStore with a local
    # Backtrader reference. Prefer that collision-free identity before any
    # provider-supplied id, which may be reused by another venue.
    details = update.get("details") or {}
    local_ref = details.get("local_ref") or update.get("local_ref")
    if type(local_ref) is int and local_ref in broker.orders:
        return broker.orders[local_ref]
    bt_order_ref = details.get("bt_order_ref") or update.get("bt_order_ref")
    if bt_order_ref in broker.orders:
        return broker.orders[bt_order_ref]
    if bt_order_ref not in (None, ""):
        try:
            normalized_ref = int(bt_order_ref)
        except (TypeError, ValueError):
            normalized_ref = None
        if normalized_ref in broker.orders:
            return broker.orders[normalized_ref]

    order_ref = broker._remote_client_order_id(update)
    sdk_mode = bool(getattr(broker.store, "_sdk_mode", False))
    if sdk_mode and order_ref not in (None, ""):
        order = broker._order_for_client_ref(order_ref, update)
        if order is not None:
            return order
        # A scoped SDK client id that does not match is stronger evidence
        # than an unscoped venue order id. Fail closed on the mismatch.
        return None

    external_id = broker._remote_external_order_id(update)
    if external_id not in (None, ""):
        order = broker._orders_by_external_id.get(str(external_id))
        if order is not None:
            return order

    if order_ref not in (None, "") and not sdk_mode:
        order = broker._order_for_client_ref(order_ref, update)
        if order is not None:
            return order
        try:
            normalized_order_ref = int(str(order_ref).strip())
        except (TypeError, ValueError):
            normalized_order_ref = None
        if normalized_order_ref in broker.orders:
            return broker.orders[normalized_order_ref]
        if order_ref in broker.orders:
            return broker.orders[order_ref]

    return None


def _cache_order_identifiers(broker, order, update, *, from_store_callback=False):
    """Attach only SDK-normalized identifiers to a local Backtrader order."""
    external_id = broker._remote_external_order_id(update)
    client_order_id = broker._remote_client_order_id(update)
    if external_id not in (None, ""):
        order.addinfo(external_order_id=external_id)
        broker._orders_by_external_id[str(external_id)] = order
    if client_order_id not in (None, ""):
        order.addinfo(client_order_id=client_order_id)
        broker._remember_client_ref(order, client_order_id, update)


def _order_info_get(order, key, default=None):
    """Read order.info without triggering AutoOrderedDict auto-vivification."""
    info = getattr(order, "info", None)
    if info is None:
        return default
    getter = getattr(info, "get", None)
    if callable(getter):
        value = getter(key, default)
        return default if value in (None, "") else value
    value = getattr(info, key, default)
    return default if value in (None, "") else value


def _trade_update_is_buy(broker, update, order=None):
    side_present, is_buy = _explicit_trade_side(broker, update)
    if not side_present or is_buy is None:
        return bool(order.isbuy()) if order is not None else True
    return is_buy


def _explicit_trade_side(broker, update):
    """Return whether a trade supplied a side and its normalized direction."""
    from bt_api_py.broker_event_envelope import broker_event_trade_side

    return broker_event_trade_side(update, extract_value=_extract_update_value)


def _extract_update_value(update, *keys):
    """Read a top-level or detail payload field from a broker update."""
    from bt_api_py.broker_event_envelope import broker_event_value

    return broker_event_value(update, *keys)
