"""Gateway Broker feed qualification, position scope and read-only summaries.

The Store/host and SDK clients retain session and durable authority. These
helpers only validate the existing bindings and project Broker-local facts;
they never open a direct fallback or a provider session.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping
from decimal import Decimal, localcontext

from ...position import Position
from ...utils.log_message import get_logger

_logger = get_logger("backtrader.brokers.btapibroker._btapi_gateway_stream")


def _fail(code):
    raise GatewayExecutionStreamError("GATEWAY_STREAM_" + code)


class GatewayExecutionStreamError(RuntimeError):
    """Finite, value-free consumer error."""


class _TradeFactEntry:
    min_non_metadata_seq: int | None = None
    date: str | None = None
    date_digest: str | None = None
    date_conflict: bool = False
    time: str | None = None
    time_digest: str | None = None
    time_conflict: bool = False


def _bt_terminal(order):
    """Completed, Canceled, Rejected, Expired or Margin in BT (status is final)."""
    return order.status in (
        order.Completed,
        order.Canceled,
        order.Rejected,
        order.Expired,
        order.Margin,
    )


def _gateway_auto_bind(broker, strategy=None):
    if broker.__dict__.get("_gateway_stream_binding") is not None:
        current = broker._gateway_stream_binding.strategy
        if strategy is not None and strategy is not current:
            _fail("STRATEGY_SCOPE")
        return current
    store = broker.store
    if store is None or not getattr(store, "_gateway_mode", False):
        return None
    if strategy is None:
        cerebro = getattr(broker, "cerebro", None)
        strategies = getattr(cerebro, "runningstrats", None) or []
        if len(strategies) != 1:
            _fail("STRATEGY_SCOPE")
        strategy = strategies[0]
    if getattr(strategy, "broker", None) is not broker:
        _fail("STRATEGY_SCOPE")
    if not store.is_connected:
        # D63-03 before a binding exists (a bar feed binds at its first
        # bar): the bound per-step path is not running yet, so this is the
        # only place that can ask for a new registration. Wait instead of
        # failing; SimNow 2026-11-10: a Gateway restart in the first minute
        # of a 1-minute strategy ended it with GATEWAY_SESSION_UNAVAILABLE.
        broker._gateway_waiting_for_session = True
        if store.gateway_session_state() == "LOST":
            if not store.gateway_session_recoverable():
                _fail("SESSION_LOST")
            store.gateway_reconnect()
        if not store.is_connected:
            return None
    broker._gateway_waiting_for_session = False
    config = getattr(store, "gateway_strategy_config", None)
    configured = getattr(config, "instruments_by_ref", None)
    if not isinstance(configured, Mapping) or not configured:
        _fail("CONFIG_UNAVAILABLE")
    data_by_ref = {}
    for ref, instrument in configured.items():
        candidates = [
            data
            for data in strategy.datas
            if broker._position_key(data) in (ref, instrument.native_symbol)
        ]
        if len(candidates) != 1 or any(
            existing is candidates[0] for existing in data_by_ref.values()
        ):
            _fail("INSTRUMENT_SCOPE")
        data_by_ref[ref] = candidates[0]
    # Framework snapshot/restore requires every bound feed to have its
    # first bar.  Wait without installing a partial binding or falling
    # back to direct while live feeds are starting or disconnected.
    if any(len(data) < 1 for data in data_by_ref.values()):
        broker._gateway_waiting_for_feed = True
        return None
    sequence = getattr(store, "gateway_sequence", None)
    if sequence is None:
        _fail("SEQUENCE_SCOPE")
    store.bind_gateway_strategy(strategy, data_by_ref=data_by_ref, sequence=sequence)
    broker._gateway_waiting_for_feed = False
    return strategy


def gateway_risk_summary(broker):
    """Risk section of the Gateway execution summary (local view, no RPC).

    ``selected`` follows the strategy's configuration (D64-01).
    ``available`` is the SDK client's local reserve-route registration
    and runtime health observation. It is None when Risk is not selected,
    the facade is absent, or it has no boolean observation; a selected
    route whose local registration check fails reports False. It does not
    verify remote risk sources, order admission, or trading safety.
    ``refusals`` counts the Risk-path refusal codes this process projected.
    """
    store = broker.store
    config = getattr(store, "gateway_strategy_config", None)
    selected = getattr(config, "risk_selection", None) is not None
    available = None
    if selected:
        api = getattr(store, "gateway_api", None)
        value = getattr(api, "risk_available", None) if api is not None else None
        available = value if type(value) is bool else None
    refusals = dict(broker.__dict__.get("_gateway_risk_refusals") or {})
    return {"selected": selected, "available": available, "refusals": refusals}


def gateway_execution_stream_status(broker):
    binding = broker.__dict__.get("_gateway_stream_binding")
    if binding is None:
        if broker.__dict__.get("_gateway_waiting_for_session"):
            return "GATEWAY_UNAVAILABLE"
        return "WAITING_FEED" if broker.__dict__.get("_gateway_waiting_for_feed") else "UNBOUND"
    if broker._gateway_unreachable() or broker._gateway_session_stale(binding):
        broker._gateway_stream_check(binding, connected_required=False)
        return "GATEWAY_UNAVAILABLE"
    broker._gateway_stream_check(binding)
    return binding.state


def _gateway_notify_local(broker, binding, order):
    binding.next_idle_read = 0.0  # local work: the next step runs at once
    notice = broker._gateway_binding(binding.strategy, required=True)
    before = len(broker.notifs)
    broker.notify(order)
    if notice.armed is not None or notice.receipt is not None or notice.restored is not None:
        if len(broker.notifs) != before + 1:
            _fail("LOCAL_NOTIFICATION_QUEUE")
        binding.local_deferred.append(broker.notifs.pop())


def _gateway_require_trade_qualification(broker, data, instrument):
    """Ask the exact Gateway feed to qualify its latest delivered live tick."""
    from ...feed import DataClone
    from ...feeds.btapifeed.base_btapi_feed import BaseBtApiFeed
    from ...feeds.btapifeed.base_btapi_feed import FeedTradeQualification
    from ...feeds.btapifeed.direct_btapi_feed import DirectBtApiFeed

    source = data.data if isinstance(data, DataClone) else data
    if (
        not isinstance(source, BaseBtApiFeed)
        or isinstance(source, DirectBtApiFeed)
        or getattr(data, "replaying", False)
        or getattr(source, "replaying", False)
    ):
        _fail("FEED_NOT_TRADABLE")
    try:
        if BaseBtApiFeed.check_historical_warmup_active(source):
            _fail("FEED_NOT_TRADABLE")
        verdict = BaseBtApiFeed.check_gateway_trade_qualification(
            source, expected_store=broker.store, expected_instrument=instrument
        )
    except Exception:
        _fail("FEED_NOT_TRADABLE")
    if (
        type(verdict) is not FeedTradeQualification
        or verdict.ok is not True
        or verdict.live is not True
        or verdict.reasons != ()
        or type(verdict.expires_monotonic_ns) is not int
        or time.monotonic_ns() >= verdict.expires_monotonic_ns
    ):
        _logger.warning(
            "gateway trade qualification failed: ok=%s live=%s reasons=%s",
            getattr(verdict, "ok", None),
            getattr(verdict, "live", None),
            getattr(verdict, "reasons", None),
        )
        logging.getLogger("bt_api_ctp").warning(
            "gateway trade qualification failed: ok=%s live=%s reasons=%s",
            getattr(verdict, "ok", None),
            getattr(verdict, "live", None),
            getattr(verdict, "reasons", None),
        )
        _fail("FEED_NOT_TRADABLE")
    from bt_api_base.market_protocol import MarketSubscriptionKey

    ref = verdict.dispatch_market_ref
    try:
        if not isinstance(ref, Mapping) or set(ref) != {"key", "epoch", "sequence", "message_id"}:
            raise ValueError
        key = dict(ref["key"])
        key["instrument"] = dict(key["instrument"])
        subscription = MarketSubscriptionKey.from_dict(key)
        if (
            subscription.instrument != instrument
            or type(ref["epoch"]) is not str
            or not ref["epoch"]
            or type(ref["sequence"]) is not int
            or ref["sequence"] <= 0
            or type(ref["message_id"]) is not str
            or not ref["message_id"]
        ):
            raise ValueError
        return {
            "key": subscription.to_dict(),
            "epoch": ref["epoch"],
            "sequence": ref["sequence"],
            "message_id": ref["message_id"],
        }
    except (TypeError, ValueError, KeyError):
        _fail("FEED_NOT_TRADABLE")


def _gateway_strategy_position_observation(
    broker, binding, instrument, unit, *, order=None, close=None
):
    """Read a freshly authenticated observation for this exact strategy.

    ``order`` asks for the close capacity of that order; ``close`` is
    ``(order side, offset)`` and asks for the capacity of that bucket
    without an order (the closable view).
    """
    from bt_api_py.gateway_strategy_position import (
        GatewayStrategyPositionObservation,
        GatewayStrategyPositionResult,
    )

    try:
        if order is None and close is None:
            result = binding.api.get_strategy_position(
                binding.policy.route,
                instrument,
                quantity_unit=unit,
                timeout_seconds=binding.timeout,
            )
        elif order is None:
            # The Gateway's capacity does not depend on the asked quantity.
            result = binding.api.get_strategy_close_capacity(
                binding.policy.route,
                instrument,
                quantity_unit=unit,
                side=close[0],
                offset=close[1],
                quantity=Decimal(1),
                position_side=None,
                timeout_seconds=binding.timeout,
            )
        else:
            result = binding.api.get_strategy_close_capacity(
                binding.policy.route,
                instrument,
                quantity_unit=unit,
                side="buy" if order.isbuy() else "sell",
                offset=order.info.get("offset"),
                quantity=Decimal(str(abs(order.size))),
                position_side=order.info.get("position_side"),
                timeout_seconds=binding.timeout,
            )
        if type(result) is not GatewayStrategyPositionResult or result.outcome != "OBSERVED":
            _fail("STRATEGY_POSITION_UNAVAILABLE")
        observation = result.observation
        if (
            type(observation) is not GatewayStrategyPositionObservation
            or observation.binding != binding.host._binding
            or observation.instrument != instrument
            or observation.quantity_unit != unit
            or not binding.api.strategy_position_is_current(
                binding.policy.route, observation, max_age_seconds=5.0
            )
        ):
            _fail("STRATEGY_POSITION_UNAVAILABLE")
        if order is not None and (
            observation.strategy_close_available is None
            or observation.strategy_close_available < Decimal(str(abs(order.size)))
        ):
            _fail("STRATEGY_CLOSE_UNAVAILABLE")
        return observation
    except GatewayExecutionStreamError:
        raise
    except Exception:
        _fail("STRATEGY_POSITION_UNAVAILABLE")


def _gateway_position_scope(broker, data):
    """(binding, instrument, quantity unit) of a bound feed, from its declared rules."""
    from bt_api_base.market_protocol import MarketInstrumentKey

    binding = broker.__dict__.get("_gateway_stream_binding")
    if binding is None:
        _fail("FEED_NOT_READY")
    broker._gateway_stream_check(binding)
    refs = [ref for ref, feed in binding.feeds.items() if feed is data]
    if len(refs) != 1:
        _fail("INSTRUMENT_SCOPE")
    instrument = binding.instruments[refs[0]]
    metadata = getattr(broker.store, "contract_metadata", None) or {}
    row = metadata.get(instrument.native_symbol) if isinstance(metadata, Mapping) else None
    if not isinstance(row, Mapping):
        _fail("STRATEGY_POSITION_UNIT_UNAVAILABLE")
    declared = row.get("instrument_key")
    if isinstance(declared, Mapping):
        try:
            declared = MarketInstrumentKey.from_dict(dict(declared))
        except (TypeError, ValueError):
            _fail("INSTRUMENT_RULE_SCOPE")
    unit = row.get("quantity_unit")
    if (
        type(declared) is not MarketInstrumentKey
        or declared != instrument
        or row.get("exchange_name") != binding.policy.route
        or type(unit) is not str
        or unit not in {"base", "contracts", "lots", "native"}
    ):
        _fail("STRATEGY_POSITION_UNIT_UNAVAILABLE")
    return binding, instrument, unit


def _gateway_exact_float(size):
    try:
        value = float(size)
    except (ValueError, OverflowError):
        _fail("STRATEGY_POSITION_PRECISION_UNAVAILABLE")
    if not math.isfinite(value) or Decimal(str(value)) != size:
        _fail("STRATEGY_POSITION_PRECISION_UNAVAILABLE")
    return value


def get_closable(broker, data, side):
    """Closable view of one side; in Gateway mode from this strategy's own ledger.

    Same keys as the direct view (``None`` means unknown, never zero), so a
    strategy plans explicit close offsets the same way in both modes
    (D62-18/22/26). ``total``/``today``/``yesterday`` are what the strategy
    itself holds on that side. ``closable_today``/``closable_yesterday``
    and ``closable`` are what the Gateway would let it close with
    ``close_today``/``close_yesterday``/``close`` now, after its own
    working close orders; an offset the venue's rule does not accept (a
    plain ``close`` on SHFE/INE, a bucket close while the buckets are only
    projected) is unknown. Nothing here is an account total, and none of it
    reserves capacity: the Gateway decides again when the order arrives.
    """
    if not getattr(broker.store, "_gateway_mode", False):
        from ._btapi_direct_mode import get_closable as direct_get_closable

        return direct_get_closable(broker, data, side)
    if side not in ("long", "short"):
        _fail("STRATEGY_POSITION_SIDE_REQUIRED")
    if broker.__dict__.get("_gateway_stream_binding") is None:
        broker._gateway_auto_bind()
    binding, instrument, unit = broker._gateway_position_scope(data)
    observation = broker._gateway_strategy_position_observation(binding, instrument, unit)
    with localcontext() as context:
        context.prec = 160
        today = getattr(observation, side + "_today")
        yesterday = getattr(observation, side + "_yesterday")
        total = today + yesterday
    view = {
        "total": broker._gateway_exact_float(total),
        "today": broker._gateway_exact_float(today),
        "yesterday": broker._gateway_exact_float(yesterday),
        "frozen_close": None,
        "closable": None,
        "closable_today": None,
        "closable_yesterday": None,
        "venue": instrument.venue,
    }
    order_side = "sell" if side == "long" else "buy"
    for name, offset in (
        ("closable", "close"),
        ("closable_today", "close_today"),
        ("closable_yesterday", "close_yesterday"),
    ):
        try:
            capacity = broker._gateway_strategy_position_observation(
                binding, instrument, unit, close=(order_side, offset)
            )
        except GatewayExecutionStreamError:
            continue  # this offset is not usable now: unknown, never zero
        if (
            capacity.strategy_close_available is None
            or capacity.strategy_close_reserved is None
            or getattr(capacity, side + "_today") != today
            or getattr(capacity, side + "_yesterday") != yesterday
        ):
            continue  # the position moved between the reads: unknown
        view[name] = broker._gateway_exact_float(capacity.strategy_close_available)
        view["frozen_close"] = broker._gateway_exact_float(capacity.strategy_close_reserved)
    return view


def _gateway_position_view(broker, data, side=None):
    binding, instrument, unit = broker._gateway_position_scope(data)
    observation = broker._gateway_strategy_position_observation(binding, instrument, unit)
    with localcontext() as context:
        context.prec = 160
        long_size = observation.long_today + observation.long_yesterday
        short_size = observation.short_today + observation.short_yesterday
        if side is None:
            if long_size and short_size:
                _fail("STRATEGY_POSITION_SIDE_REQUIRED")
            size = long_size - short_size
        elif side == "long":
            size = long_size
        elif side == "short":
            size = short_size
        else:
            _fail("STRATEGY_POSITION_SIDE_REQUIRED")
    value = broker._gateway_exact_float(size)
    return Position(size=value, price=float("nan") if value else 0.0)
