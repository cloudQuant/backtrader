"""Gateway-mode execution events for ``BtApiBroker`` (iteration 60, R2-C).

In Gateway mode the account owner process publishes each strategy's typed
terminal-order and per-fill observations into the Gateway account journal.
This mixin reads them with the SDK
``bt_api_py.service_execution_event_consumer.ServiceExecutionEventConsumer``
and drives the Broker's *existing* direct-mode projection: each observation is
converted to the neutral update row the Store would produce and applied
through the same ``_apply_broker_update_row`` path, so ``Strategy.notify_order``
/ ``notify_trade``, the strategy ledger and the standard notification journal
(``bind_strategy_notification_recovery``) behave exactly as in direct mode.

Exactly-once *effect* across process restarts:

* **Order of commits.** For each page: apply every event (Broker state,
  ledger update, notification journal append - all durable before the next
  step), record the event's fact id and the order's projected state in this
  module's SQLite store, then commit the SDK cursor locally and ACK the
  Gateway. The remote ACK never runs ahead of a durable effect.
* **Re-arrival.** Events after the last committed cursor re-arrive after a
  crash. An event whose fact id is recorded is skipped. An event applied but
  not yet recorded (crash between the two writes) is applied again onto the
  same persisted order state, so it yields the same notification ids: the
  notification journal recognises them as written by an earlier process and
  this Broker does not deliver them again (they were either delivered and
  acknowledged, or replayed at ``bind_strategy_notification_recovery``). The
  ledger takes cumulative quantities, so re-application is idempotent.
* **Orders of a dead process.** Every order of a bound Strategy with a client
  order id is recorded before events for it are read. After a restart its
  non-terminal orders are rebuilt as real ``Order`` objects (same data feed,
  side, size, price, ledger intent and executed state) so later events keep
  projecting. Not rebuilt: parent/OCO links, ``executed.exbits`` history and
  the Broker's in-memory ``Position`` (the ledger is the durable position).
* **Fills before their order.** A fill whose provider order id is not linked
  yet is kept durably and applied right before the order observation that
  links it, as the direct path's deferred fills are.

Remaining at-least-once windows (documented, not hidden): a Strategy callback
that ran but whose notification-journal ACK was lost is replayed once with
the same ``notification_id`` (as in direct mode); a crash after an order
notification was journaled but before its Trade was journaled replays the
order only. Fees (iteration 60 R3): a Gateway trade observation carries the
provider fee of the fill when the provider supplies it (Base execution event
v2); the row then has ``fee``/``fee_currency``/``fee_unit`` like a direct fill
row, and a later event for the same fill with a higher fee is the repeated-fill
fee correction of the direct path (``notify_fee_correction``). A fill without a
fee is booked with ``commission_source="unavailable"`` exactly as a fee-less
direct fill.

Fee corrections after a restart (iteration 60, post-acceptance). Each order
record also keeps the order's provider fee totals and fee corrections, and
every applied fill (fill fact -> quantity, price, booked fee) is stored in the
same transaction as the fact. A rebuilt non-terminal order gets them back, so
a later correction of a fill the previous process applied is the live
repeated-fill correction (never a second fill) and new fills keep the
cumulative fee the strategy ledger already has. A terminal order of a previous
process is not rebuilt: a correction of one of its fills goes to the
notification journal's applied-fill index (``_apply_durable_fill_fee``), which
books the ledger fee once and delivers ``notify_fee_correction`` with a
rebuilt read-only order and Trade snapshot. Only a fill the index does not
know (or a new fill of such an order) is still counted as orphaned.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from ...utils.log_message import get_logger

_logger = get_logger(__name__)

_STORE_SCHEMA = "backtrader.gateway_execution_projection.v1"
_MAX_DEFERRED = 10_000
_RETAIN_FACTS = 100_000

# Neutral ``ExecutionOrderRecord.status`` -> (canonical Broker status, terminal).
_STATUS = {
    "open": ("accepted", False),
    "trigger_pending": ("accepted", False),
    "triggered": ("accepted", False),
    "partially_filled": ("partial", False),
    "filled": ("completed", True),
    "canceled": ("canceled", True),
    "partially_filled_canceled": ("canceled", True),
    "partially_filled_terminal": ("canceled", True),
    "terminal_unfilled": ("canceled", True),
    "rejected": ("rejected", True),
    "unknown": ("unknown", False),
}


class GatewayExecutionEventsError(RuntimeError):
    """Finite, value-free failure of the Gateway execution projection."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _decimal_text(value) -> str:
    number = Decimal(str(value))
    return "0" if number == 0 else format(number.normalize(), "f")


def order_update_row(observation, *, data_name, local_ref=None):
    """The neutral Broker update row for one ``AccountExecutionOrderObservation``."""

    record = observation.order
    # An undeclared provider status is not projected: mark the order's
    # execution unknown (fail-closed) instead of raising a bare ``KeyError``
    # that would escape ``_poll_gateway_execution_events``'s never-raises
    # contract without disabling trading via ``_fail_gateway_binding``.
    status, terminal = (
        _STATUS.get(record.status, ("unknown", False))
        if isinstance(record.status, str)
        else ("unknown", False)
    )
    if status == "accepted" and Decimal(record.filled_quantity) > 0:
        status = "partial"
    row = {
        "kind": "order",
        "status": status,
        "terminal_confirmed": terminal,
        "execution_unknown": status == "unknown",
        "execution_source": "trades",
        "external_order_id": record.order_id,
        "order_id": record.order_id,
        "data_name": data_name,
        "side": record.side,
        "quantity": _decimal_text(record.quantity),
        "filled_quantity": _decimal_text(record.filled_quantity),
        "quantity_unit": record.qty_unit,
    }
    if record.intent_binding == "verified":
        row["client_order_id"] = record.client_order_id
    if local_ref is not None:
        row["local_ref"] = local_ref
    return row


def trade_update_row(observation, *, data_name, local_ref=None):
    """The neutral Broker update row for one ``AccountExecutionTradeObservation``."""

    record = observation.trade
    row = {
        "kind": "trade",
        "trade_id": record.trade_id,
        "data_name": data_name,
        "side": record.side,
        "quantity": _decimal_text(record.quantity),
        "price": _decimal_text(record.price),
        "quantity_unit": record.qty_unit,
    }
    if record.order_id is not None:
        row["external_order_id"] = record.order_id
        row["order_id"] = record.order_id
    if record.traded_at_utc is not None:
        row["timestamp"] = record.traded_at_utc
    fee = getattr(observation, "fee", None)
    if fee is not None:
        # The provider fee of this fill, in its explicit currency (direct parity).
        row["fee"] = fee
        row["fee_currency"] = observation.fee_currency
        row["fee_unit"] = "currency"
    if local_ref is not None:
        row["local_ref"] = local_ref
    return row


class GatewayExecutionProjectionStore:
    """One Strategy's durable projection: order bindings, applied facts, deferred fills."""

    def __init__(self, path, binding):
        self._binding = json.dumps(binding, sort_keys=True, separators=(",", ":"))
        db = None
        try:
            db = sqlite3.connect(str(path), isolation_level=None)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1), schema TEXT NOT NULL,
                    binding TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS orders (
                    client_order_id TEXT PRIMARY KEY, record TEXT NOT NULL,
                    alive INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS external_orders (
                    order_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS external_order_instruments (
                    order_id TEXT PRIMARY KEY, identity TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS facts (
                    fact_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL, outcome TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deferred (
                    fact_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, cursor INTEGER NOT NULL,
                    row TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS order_fills (
                    fill_key TEXT PRIMARY KEY, client_order_id TEXT NOT NULL,
                    record TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS order_fills_client ON order_fills(client_order_id);
                """)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT schema, binding FROM meta WHERE id=1").fetchone()
            if row is None:
                db.execute("INSERT INTO meta VALUES (1, ?, ?)", (_STORE_SCHEMA, self._binding))
            elif row != (_STORE_SCHEMA, self._binding):
                raise GatewayExecutionEventsError("PROJECTION_STORE_BINDING_MISMATCH")
            db.execute("COMMIT")
            self._db = db
        except BaseException as exc:
            if db is not None:
                try:
                    if getattr(db, "in_transaction", False):
                        db.execute("ROLLBACK")
                except Exception:
                    pass
                finally:
                    try:
                        db.close()
                    except Exception:
                        pass
            if isinstance(exc, sqlite3.Error):
                raise GatewayExecutionEventsError("PROJECTION_STORE_UNAVAILABLE") from None
            raise

    def _write(self, statements):
        try:
            self._db.execute("BEGIN IMMEDIATE")
            for sql, args in statements:
                self._db.execute(sql, args)
            self._db.execute("COMMIT")
        except sqlite3.Error:
            if self._db.in_transaction:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise GatewayExecutionEventsError("PROJECTION_STORE_FAILED") from None

    @staticmethod
    def _order_statement(client_order_id, record):
        return (
            "INSERT INTO orders VALUES (?, ?, ?) ON CONFLICT(client_order_id) DO UPDATE SET "
            "record=excluded.record, alive=excluded.alive",
            (client_order_id, json.dumps(record, sort_keys=True), int(record["alive"])),
        )

    def put_order(self, client_order_id, record):
        self._write([self._order_statement(client_order_id, record)])

    def has_order(self, client_order_id):
        return (
            self._db.execute(
                "SELECT 1 FROM orders WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
            is not None
        )

    def order_record(self, client_order_id):
        row = self._db.execute(
            "SELECT record FROM orders WHERE client_order_id=?", (client_order_id,)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def alive_orders(self):
        rows = self._db.execute(
            "SELECT client_order_id, record FROM orders WHERE alive=1 ORDER BY rowid"
        ).fetchall()
        return [(cid, json.loads(record)) for cid, record in rows]

    def link_external(self, order_id, client_order_id, instrument, side, quantity_unit):
        current = self.client_for_external(order_id)
        identity = _execution_identity(instrument, side, quantity_unit)
        known = self.instrument_for_external(order_id)
        if current not in (None, client_order_id):
            raise GatewayExecutionEventsError("EXTERNAL_ORDER_ID_CONFLICT")
        if known is not None and known != identity:
            raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
        statements = []
        if current is None:
            statements.append(
                ("INSERT INTO external_orders VALUES (?, ?)", (order_id, client_order_id))
            )
        if known is None:
            statements.append(
                (
                    "INSERT INTO external_order_instruments VALUES (?, ?)",
                    (order_id, json.dumps(identity, separators=(",", ":"))),
                )
            )
        if statements:
            self._write(statements)

    def client_for_external(self, order_id):
        row = self._db.execute(
            "SELECT client_order_id FROM external_orders WHERE order_id=?", (order_id,)
        ).fetchone()
        return None if row is None else row[0]

    def instrument_for_external(self, order_id):
        row = self._db.execute(
            "SELECT identity FROM external_order_instruments WHERE order_id=?", (order_id,)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def has_fact(self, fact_id):
        return (
            self._db.execute("SELECT 1 FROM facts WHERE fact_id=?", (fact_id,)).fetchone()
            is not None
        )

    def record_fact(self, fact_id, cursor, outcome, orders=(), undefer=None, fills=()):
        statements = [
            (
                "INSERT OR IGNORE INTO facts VALUES (?, ?, ?)",
                (fact_id, cursor, outcome),
            ),
            ("DELETE FROM facts WHERE cursor < ?", (cursor - _RETAIN_FACTS,)),
        ]
        statements.extend(self._order_statement(cid, record) for cid, record in orders)
        statements.extend(
            (
                "INSERT INTO order_fills VALUES (?, ?, ?) ON CONFLICT(fill_key) DO UPDATE SET "
                "client_order_id=excluded.client_order_id, record=excluded.record",
                (fill_key, cid, json.dumps(record, sort_keys=True)),
            )
            for fill_key, cid, record in fills
        )
        # A terminal order is never rebuilt: its fills are not needed here any
        # more (a late fee of one of them goes to the applied-fill index).
        statements.extend(
            ("DELETE FROM order_fills WHERE client_order_id=?", (cid,))
            for cid, record in orders
            if not record["alive"]
        )
        if undefer is not None:
            statements.append(("DELETE FROM deferred WHERE fact_id=?", (undefer,)))
        self._write(statements)

    def fills_for(self, client_order_id):
        """``[(trade_key, record)]`` of the fills applied to one live order."""
        rows = self._db.execute(
            "SELECT fill_key, record FROM order_fills WHERE client_order_id=? ORDER BY rowid",
            (client_order_id,),
        ).fetchall()
        return [(tuple(json.loads(key)), json.loads(record)) for key, record in rows]

    def defer(self, fact_id, order_id, cursor, row):
        count = self._db.execute("SELECT COUNT(*) FROM deferred").fetchone()[0]
        if count >= _MAX_DEFERRED:
            raise GatewayExecutionEventsError("DEFERRED_FILLS_CAPACITY")
        self._write(
            [
                (
                    "INSERT OR IGNORE INTO deferred VALUES (?, ?, ?, ?)",
                    (fact_id, order_id, cursor, json.dumps(row, sort_keys=True)),
                )
            ]
        )

    def deferred_for(self, order_id):
        rows = self._db.execute(
            "SELECT fact_id, cursor, row FROM deferred WHERE order_id=? ORDER BY cursor",
            (order_id,),
        ).fetchall()
        return [(fact_id, cursor, json.loads(row)) for fact_id, cursor, row in rows]

    def is_deferred(self, fact_id):
        return (
            self._db.execute("SELECT 1 FROM deferred WHERE fact_id=?", (fact_id,)).fetchone()
            is not None
        )

    def close(self):
        self._db.close()


def _order_record(broker, order, strategy_ref, client_order_id):
    info = broker._order_info_get
    executed = order.executed
    original_ref = info(order, "notification_ref")
    return {
        "client_order_id": client_order_id,
        "strategy_ref": strategy_ref,
        "ref": int(order.ref if type(original_ref) is not int else original_ref),
        "data_name": broker._position_key(order.data),
        "side": "buy" if order.isbuy() else "sell",
        "size": float(order.size),
        "price": None if order.price is None else float(order.price),
        "exectype": None if order.exectype is None else int(order.exectype),
        "status": int(order.status),
        "alive": bool(order.alive()),
        "executed": {
            "size": float(executed.size or 0.0),
            "price": float(executed.price or 0.0),
            "value": float(executed.value or 0.0),
            "comm": float(executed.comm or 0.0),
        },
        "info": {
            key: info(order, key)
            for key in (
                "strategy_ledger_intent_id",
                "external_order_id",
                "quantity_unit",
                "position_side",
                "offset",
                "remote_terminal_status",
                "remote_terminal_filled",
                # Fee state (post-acceptance): a rebuilt order keeps booking the
                # cumulative fee the ledger has and numbering its corrections.
                "provider_fee_totals",
                "fee_corrections",
                "fee_corrections_journaled",
                "commission_source",
                "actual_commission_known",
                "pnl_status",
                "execution_commission_unavailable",
                "execution_pnl_unavailable",
            )
            if info(order, key) is not None
        },
    }


class _GatewayExecutionBinding:
    def __init__(self, strategy, strategy_ref, consumer, store, data_names, acknowledge):
        self.strategy = strategy
        self.strategy_ref = strategy_ref
        self.consumer = consumer
        self.store = store
        self.data_names = data_names
        self.acknowledge = acknowledge
        self.live = {}
        self._persisted_orders_store = store
        self._persisted_orders = set()
        self.state = "ACTIVE"
        self.counters = {"applied": 0, "skipped": 0, "orphaned": 0, "deferred": 0, "fenced": 0}


__all__ = (
    "GatewayExecutionEventsError",
    "GatewayExecutionProjectionStore",
    "order_update_row",
    "trade_update_row",
)


def bind_gateway_execution_events(
    broker,
    strategy,
    consumer,
    directory,
    *,
    data_names=None,
    acknowledge="after_apply",
):
    """Consume ``strategy``'s Gateway execution stream; return rebuilt order count.

    ``consumer`` is the SDK ``ServiceExecutionEventConsumer`` of this
    Strategy's execution stream. ``bind_strategy_notification_recovery``
    must be bound first (its journal is how a re-applied event is
    recognised). ``data_names`` maps the neutral ``instrument_id`` to the
    Backtrader data name (default: a data whose name equals the
    ``instrument_id`` or ``native_symbol``). ``acknowledge="after_apply"``
    ACKs each page right after it was applied; ``"manual"`` leaves the
    ACK to ``acknowledge_gateway_execution_events()`` (the committed
    cursor is ACKed first on the next poll anyway).
    """

    from bt_api_py.service_execution_event_consumer import ServiceExecutionEventConsumer

    if type(consumer) is not ServiceExecutionEventConsumer:
        raise ValueError("a bt_api_py ServiceExecutionEventConsumer is required")
    if acknowledge not in ("after_apply", "manual"):
        raise ValueError("acknowledge must be 'after_apply' or 'manual'")
    recoveries = getattr(broker, "_strategy_notification_recovery", None) or {}
    if id(strategy) not in recoveries:
        raise ValueError("bind_strategy_notification_recovery must be bound first")
    params = getattr(strategy, "p", None)
    strategy_ref = getattr(params, "strategy_ref", None)
    account_ref = getattr(params, "account_ref", None)
    if not all(type(value) is str and value for value in (strategy_ref, account_ref)):
        raise ValueError("the strategy needs strategy_ref and account_ref params")
    bindings = broker._gateway_execution_bindings
    if bindings is None:
        bindings = broker._gateway_execution_bindings = {}
    if id(strategy) in bindings:
        raise ValueError("this strategy already consumes Gateway execution events")
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    import hashlib

    stem = hashlib.sha256(f"{account_ref}\0{strategy_ref}".encode()).hexdigest()[:24]
    store = GatewayExecutionProjectionStore(
        folder / f"{stem}.gateway-execution.sqlite3",
        {
            "account_ref": account_ref,
            "strategy_ref": strategy_ref,
            "consumer": consumer.binding_digest,
        },
    )
    binding = _GatewayExecutionBinding(
        strategy, strategy_ref, consumer, store, dict(data_names or {}), acknowledge
    )
    try:
        rebuilt = broker._rehydrate_gateway_orders(binding)
    except BaseException:
        store.close()
        raise
    bindings[id(strategy)] = binding
    return rebuilt


def poll_gateway_execution_events(broker, strategy=None):
    """Read, apply and commit one page per bound Strategy; return applied events.

    A failure disables trading and raises ``GatewayExecutionEventsError``;
    nothing after the failing event is committed, so it is read again.
    """

    applied = 0
    for binding in broker._gateway_targets(strategy):
        applied += broker._poll_gateway_binding(binding)
    return applied


def acknowledge_gateway_execution_events(broker, strategy=None):
    """ACK the committed cursor of each bound Strategy (``acknowledge="manual"``)."""

    from bt_api_py.service_execution_event_consumer import ServiceExecutionEventConsumerError

    for binding in broker._gateway_targets(strategy):
        try:
            binding.consumer.acknowledge()
        except ServiceExecutionEventConsumerError as error:
            raise GatewayExecutionEventsError(error.code) from None


def gateway_execution_events_state(broker, strategy):
    binding = (broker._gateway_execution_bindings or {}).get(id(strategy))
    if binding is None:
        return None
    return {"state": binding.state, **binding.counters}


def remember_gateway_order(broker, order):
    """Record ``order``'s binding now (otherwise done before every read)."""

    binding = (broker._gateway_execution_bindings or {}).get(id(getattr(order, "owner", None)))
    if binding is not None:
        broker._remember_gateway_order(binding, order)


def close_gateway_execution_events(broker):
    for binding in (broker._gateway_execution_bindings or {}).values():
        binding.store.close()
    broker._gateway_execution_bindings = None


def _poll_gateway_execution_events(broker):
    """``next()`` hook: never raises; a failure has already disabled trading."""

    if not broker._gateway_execution_bindings:
        return
    try:
        broker.poll_gateway_execution_events()
    except GatewayExecutionEventsError as error:
        _logger.error("gateway execution events failed (%s); will retry", error.code)
    except Exception as error:
        for binding in (broker._gateway_execution_bindings or {}).values():
            if binding.state == "ACTIVE":
                broker._fail_gateway_binding(binding, "GATEWAY_EXECUTION_POLL_FAILED")
        _logger.error(
            "gateway execution events failed unexpectedly (%s); trading disabled",
            type(error).__name__,
        )


def _gateway_targets(broker, strategy):
    bindings = broker._gateway_execution_bindings or {}
    if strategy is None:
        return [b for b in bindings.values() if b.state == "ACTIVE"]
    binding = bindings.get(id(strategy))
    return [] if binding is None or binding.state != "ACTIVE" else [binding]


def _poll_gateway_binding(broker, binding):
    from bt_api_py.service_execution_event_consumer import ServiceExecutionEventConsumerError

    try:
        for order in list(broker.orders.values()):
            if getattr(order, "owner", None) is binding.strategy:
                broker._remember_gateway_order(binding, order)
        page = binding.consumer.read()
        applied = 0
        for event in page.events:
            if binding.store.has_fact(event.event_id) or binding.store.is_deferred(event.event_id):
                binding.counters["skipped"] += 1
                continue
            applied += broker._apply_gateway_event(binding, event)
        binding.consumer.commit(page)
        if binding.acknowledge == "after_apply":
            binding.consumer.acknowledge()
        return applied
    except ServiceExecutionEventConsumerError as error:
        broker._fail_gateway_binding(binding, error.code)
        raise GatewayExecutionEventsError(error.code) from None
    except GatewayExecutionEventsError as error:
        broker._fail_gateway_binding(binding, error.code)
        raise
    except Exception as error:
        code = (
            "PROJECTION_STORE_FAILED"
            if isinstance(error, sqlite3.Error)
            else "GATEWAY_EXECUTION_EVENT_FAILED"
        )
        broker._fail_gateway_binding(binding, code)
        raise GatewayExecutionEventsError(code) from None


def _fail_gateway_binding(broker, binding, code):
    binding.state = "FAILED"
    broker._trading_enabled = False
    _logger.error("gateway execution projection failed; trading disabled (%s)", code)


def _instrument_identity(instrument):
    # The SDK's MarketInstrumentKey supplies all six fields. Missing optional
    # fields remain explicit in synthetic event fixtures, never wildcards.
    fields = ("provider", "venue", "environment", "product_type", "instrument_id", "native_symbol")
    values = [getattr(instrument, name, None) for name in fields]
    if any(type(value) is not str or not value for value in values[-2:]):
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    return values


def _execution_identity(instrument, side, quantity_unit):
    if side not in ("buy", "sell") or type(quantity_unit) is not str or not quantity_unit:
        raise GatewayExecutionEventsError("EXECUTION_ORDER_CONTRACT_MISMATCH")
    return _instrument_identity(instrument) + [side, quantity_unit]


def _validate_trade_row(broker, order, row):
    expected_unit = broker._order_info_get(order, "quantity_unit")
    if row.get("side") != ("buy" if order.isbuy() else "sell") or (
        expected_unit is not None and row.get("quantity_unit") != expected_unit
    ):
        raise GatewayExecutionEventsError("EXECUTION_ORDER_CONTRACT_MISMATCH")
    try:
        quantity = Decimal(str(row.get("quantity")))
        price = Decimal(str(row.get("price")))
        if not quantity.is_finite() or quantity <= 0 or not price.is_finite() or price <= 0:
            raise ValueError
    except (ValueError, ArithmeticError):
        raise GatewayExecutionEventsError("EXECUTION_ORDER_CONTRACT_MISMATCH") from None


def _gateway_data_name(broker, binding, instrument):
    mapped = binding.data_names.get(instrument.instrument_id)
    if mapped is not None:
        return mapped
    for data in getattr(binding.strategy, "datas", ()) or ():
        if getattr(data, "_name", None) in (instrument.instrument_id, instrument.native_symbol):
            return data._name
    return None


def _remember_gateway_order(broker, binding, order):
    client_order_id = broker._order_info_get(order, "client_order_id")
    if client_order_id in (None, ""):
        return
    client_order_id = str(client_order_id)
    if binding._persisted_orders_store is not binding.store:
        binding._persisted_orders_store = binding.store
        binding._persisted_orders = set()
    known = binding.live.get(client_order_id)
    if known is order and client_order_id in binding._persisted_orders:
        return
    if known is not None and known is not order:
        raise GatewayExecutionEventsError("CLIENT_ORDER_ID_REUSED")
    if not binding.store.has_order(client_order_id):
        binding.store.put_order(
            client_order_id,
            _order_record(broker, order, binding.strategy_ref, client_order_id),
        )
    binding.live[client_order_id] = order
    binding._persisted_orders.add(client_order_id)


def _apply_gateway_event(broker, binding, event):
    from bt_api_base.execution_row_observation_protocol import EXECUTION_ORDER_EVENT_KIND

    observation = event.observation
    if event.kind == EXECUTION_ORDER_EVENT_KIND:
        return broker._apply_gateway_order(binding, event, observation)
    return broker._apply_gateway_trade(binding, event, observation)


def _apply_gateway_order(broker, binding, event, observation):
    record = observation.order
    client_order_id = record.client_order_id if record.intent_binding == "verified" else None
    order = binding.live.get(client_order_id) if client_order_id is not None else None
    deferred = binding.store.deferred_for(record.order_id)
    identity = _execution_identity(record.instrument, record.side, record.qty_unit)
    if any(row.get("_gateway_instrument_identity") != identity for _, _, row in deferred):
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    if order is None:
        # Not an order of this Strategy that this process can project
        # (unknown binding or terminal before a restart): counted only,
        # and so are its fills, now and later.
        if client_order_id is not None:
            binding.store.link_external(
                record.order_id, client_order_id, record.instrument, record.side, record.qty_unit
            )
        for fact_id, cursor, _row in deferred:
            binding.counters["orphaned"] += 1
            binding.store.record_fact(fact_id, cursor, "orphaned", undefer=fact_id)
        binding.counters["orphaned"] += 1
        binding.store.record_fact(event.event_id, event.cursor, "orphaned")
        return 0
    data_name = broker._gateway_data_name(binding, record.instrument)
    if data_name is None or data_name != broker._position_key(order.data):
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    expected_unit = broker._order_info_get(order, "quantity_unit")
    if record.side != ("buy" if order.isbuy() else "sell") or (
        expected_unit is not None and record.qty_unit != expected_unit
    ):
        raise GatewayExecutionEventsError("EXECUTION_ORDER_CONTRACT_MISMATCH")
    # Validate every deferred fill before binding the external ID or applying
    # any of them: a later conflicting row must not partially mutate the order.
    if any(row.get("data_name") != data_name for _, _, row in deferred):
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    for _, _, row in deferred:
        _validate_trade_row(broker, order, row)
    binding.store.link_external(
        record.order_id, client_order_id, record.instrument, record.side, record.qty_unit
    )
    # Fills reported before this order observation go first (direct parity).
    for fact_id, cursor, row in deferred:
        row.pop("_gateway_instrument_identity", None)
        row["local_ref"] = order.ref
        broker._apply_broker_update_row(row)
        binding.store.record_fact(
            fact_id,
            cursor,
            "applied",
            orders=[broker._gateway_order_snapshot(binding, client_order_id, order)],
            undefer=fact_id,
            fills=broker._gateway_fill_rows(row, client_order_id),
        )
        binding.counters["applied"] += 1
    broker._apply_broker_update_row(
        order_update_row(observation, data_name=data_name, local_ref=order.ref)
    )
    binding.store.record_fact(
        event.event_id,
        event.cursor,
        "applied",
        orders=[broker._gateway_order_snapshot(binding, client_order_id, order)],
    )
    binding.counters["applied"] += 1
    return 1


def _apply_gateway_trade(broker, binding, event, observation):
    record = observation.trade
    data_name = broker._gateway_data_name(binding, record.instrument)
    if data_name is None:
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    client_order_id = (
        binding.store.client_for_external(record.order_id) if record.order_id is not None else None
    )
    order = binding.live.get(client_order_id) if client_order_id is not None else None
    if client_order_id is not None and (
        binding.store.instrument_for_external(record.order_id)
        != _execution_identity(record.instrument, record.side, record.qty_unit)
    ):
        # Old records lacking an order-observation identity are unproven.
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    if order is None:
        if client_order_id is not None:
            saved_order = binding.store.order_record(client_order_id)
            if saved_order is not None and saved_order.get("data_name") != data_name:
                raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
        if record.order_id is not None and client_order_id is not None:
            # An order of this Strategy that is not rebuilt (terminal before
            # a restart): a fill the journal's applied-fill index knows can
            # still carry a late fee; anything else is only counted.
            row = trade_update_row(observation, data_name=data_name)
            outcome = broker._apply_durable_fill_fee(broker._trade_dedupe_key(row), row)
            if outcome is not None:
                counter = {"fee_corrected": "applied", "fee_fenced": "fenced"}
                binding.counters[counter.get(outcome, "skipped")] += 1
                binding.store.record_fact(event.event_id, event.cursor, outcome)
                return int(outcome == "fee_corrected")
        if record.order_id is None or client_order_id is not None:
            # No provider order identity, or an order this process cannot
            # rebuild (terminal or unknown): never applied, only counted.
            binding.counters["orphaned"] += 1
            binding.store.record_fact(event.event_id, event.cursor, "orphaned")
            return 0
        row = trade_update_row(observation, data_name=data_name)
        row["_gateway_instrument_identity"] = _execution_identity(
            record.instrument, record.side, record.qty_unit
        )
        binding.store.defer(event.event_id, record.order_id, event.cursor, row)
        binding.counters["deferred"] += 1
        return 0
    if data_name != broker._position_key(order.data):
        raise GatewayExecutionEventsError("EXECUTION_INSTRUMENT_MISMATCH")
    row = trade_update_row(observation, data_name=data_name, local_ref=order.ref)
    _validate_trade_row(broker, order, row)
    broker._apply_broker_update_row(row)
    binding.store.record_fact(
        event.event_id,
        event.cursor,
        "applied",
        orders=[broker._gateway_order_snapshot(binding, client_order_id, order)],
        fills=broker._gateway_fill_rows(row, client_order_id),
    )
    binding.counters["applied"] += 1
    return 1


def _gateway_fill_rows(broker, row, client_order_id):
    """The applied (or fee-corrected) fill of ``row``, stored with its fact."""
    trade_key = broker._trade_dedupe_key(row)
    applied = (broker.__dict__.get("_applied_fill_fees") or {}).get(trade_key)
    if trade_key is None or applied is None:
        return ()
    _order, quantity, price, fee, currency = applied
    return (
        (
            json.dumps(list(trade_key)),
            client_order_id,
            {
                "quantity": str(quantity),
                "price": str(price),
                "fee": None if fee is None else str(fee),
                "currency": currency,
            },
        ),
    )


def _gateway_order_snapshot(broker, binding, client_order_id, order):
    # A terminal order stays in this process's map, as it stays in
    # ``broker.orders``: later rows still reach it (direct parity). Only
    # non-terminal orders are rebuilt after a restart.
    return client_order_id, _order_record(broker, order, binding.strategy_ref, client_order_id)


def _rehydrate_gateway_orders(broker, binding):
    from ...order import BuyOrder, SellOrder

    datas = {
        getattr(data, "_name", None): data
        for data in (getattr(binding.strategy, "datas", ()) or ())
    }
    rebuilt = 0
    for client_order_id, record in binding.store.alive_orders():
        data = datas.get(record["data_name"])
        if data is None or record.get("strategy_ref") != binding.strategy_ref:
            raise GatewayExecutionEventsError("ORDER_REHYDRATION_UNAVAILABLE")
        kind = BuyOrder if record["side"] == "buy" else SellOrder
        order = kind(
            owner=binding.strategy,
            data=data,
            size=abs(record["size"]),
            price=record["price"],
            exectype=record["exectype"],
            simulated=False,
        )
        order.addcomminfo(broker.getcommissioninfo(data))
        order.broker = broker
        executed = record["executed"]
        order.executed.size = executed["size"]
        order.executed.price = executed["price"]
        order.executed.value = executed["value"]
        order.executed.comm = executed["comm"]
        order.executed.remsize = order.size - executed["size"]
        order.status = record["status"]
        order.addinfo(
            client_order_id=client_order_id,
            gateway_rehydrated=True,
            notification_ref=int(record["ref"]),
        )
        order.addinfo(**record.get("info", {}))
        broker.orders[order.ref] = order
        external = record.get("info", {}).get("external_order_id")
        if external:
            broker._orders_by_external_id[str(external)] = order
        binding.live[client_order_id] = order
        binding._persisted_orders.add(client_order_id)
        broker._restore_gateway_fills(binding, client_order_id, order)
        rebuilt += 1
    return rebuilt


def _restore_gateway_fills(broker, binding, client_order_id, order):
    """Give a rebuilt order back its applied fills and delivered fee corrections.

    The fills come from the same transactions as the order record, so a
    re-read event that was applied but not recorded is applied again onto
    the same state (and yields the journaled notification ids), while a
    later report of a recorded fill is a repeated fill: at most a fee
    correction, never a second fill.
    """
    applied = broker.__dict__.setdefault("_applied_fill_fees", {})
    for trade_key, fill in binding.store.fills_for(client_order_id):
        fee = fill.get("fee")
        applied[trade_key] = (
            order,
            Decimal(fill["quantity"]),
            Decimal(fill["price"]),
            None if fee is None else Decimal(fee),
            fill.get("currency"),
        )
        broker._seen_trade_ids.add(trade_key)
    corrections = order.info.get("fee_corrections") or ()
    if corrections:
        # Delivered by the previous process (or replayed at bind time).
        done = binding.strategy.__dict__.setdefault("_fee_corrections_applied", {})
        done[order.ref] = max(int(entry.get("sequence") or 0) for entry in corrections)


def _gateway_previous_process_duplicate(broker, order, event_id):
    """Whether ``event_id`` is a re-applied Gateway event journaled by an earlier process."""

    owner = getattr(order, "owner", None)
    if id(owner) not in (broker._gateway_execution_bindings or {}):
        return False
    recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(id(owner))
    return recovery is not None and event_id in recovery.previous_process_ids
