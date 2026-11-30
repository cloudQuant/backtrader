"""I77-04 snapshot-golden capture (iteration 77).

Drives the Direct-mode Broker through the acceptance-matrix scenarios with
the frozen fake facade (tests/unit/brokers/direct/_fakes.py) and records a
JSON-comparable snapshot per scenario:

  order refs and local_seq, order status/notification sequences, positions,
  cash/value, error codes, final state files (pending markers, snapshot).

The output feeds tests/iter77/goldens/direct/i77_04_direct_golden.json.
Re-run with:

    python tests/iter77/tools/i77_04_capture_direct_golden.py <out.json>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

import pytest  # noqa: E402

pytest.importorskip("bt_api_py", reason="direct mode needs the bt_api_py SDK DTOs")

import backtrader as bt  # noqa: E402
from tests.unit.brokers.direct._fakes import (  # noqa: E402
    SYMBOL,
    TODAY,
    VENUE,
    drain,
    last_status,
    order_event,
    trade_event,
)


def _order(broker, strategy, feed, side="buy", size=1, **kwargs):
    kwargs.setdefault("price", 3500.0)
    kwargs.setdefault("exectype", bt.Order.Limit)
    method = broker.buy if side == "buy" else broker.sell
    return method(strategy, feed, size, **kwargs)


def _accept(env, broker, order, sys_id):
    call = env.api.place_calls[-1]
    env.api.push(
        order_event(
            call.identity,
            "accepted",
            sys_id=sys_id,
            side="buy" if order.isbuy() else "sell",
            offset=order.info.get("offset") or "open",
            qty=abs(order.size),
        )
    )
    broker.next()


def _scenario_open_partial_reject_duplicate(env):
    broker = env.start(first_init=True)
    order = _order(broker, env.strategy, env.feed, size=2, offset="open")
    _accept(env, broker, order, "1001")
    env.api.push(trade_event("T1", sys_id="1001", qty=1, price=3500.0))
    broker.next()
    env.api.push(trade_event("T1", sys_id="1001", qty=1, price=3500.0))  # duplicate
    broker.next()
    env.api.push(order_event(order.info and env.api.place_calls[0].identity, "rejected"))
    broker.next()
    return broker, [order]


def _scenario_cancel(env):
    broker = env.start(first_init=True)
    order = _order(broker, env.strategy, env.feed, size=1, offset="open")
    _accept(env, broker, order, "2001")
    broker.cancel(order)
    env.api.auto_cancel_events = True
    env.api.push(order_event(env.api.place_calls[0].identity, "cancelled"))
    broker.next()
    return broker, [order]


def _scenario_unknown_and_stop(env):
    """Historical replay only: the queued outcome was never consumed.

    The original name is retained to reproduce the frozen snapshot. This
    scenario neither injected an UNKNOWN send nor called stop().
    """
    broker = env.start(first_init=True)
    order = _order(broker, env.strategy, env.feed, size=1, offset="open")
    env.api.outcomes.append({"sent": False, "error_code": None})
    broker.next()
    return broker, [order]


def capture_unknown_send_recovery_and_stop(env):
    """Capture a new UNKNOWN path without changing the historical goldens.

    Recovery uses an intentionally incomplete fake order query; an empty but
    complete query could instead resolve the marker as absent at the venue.
    """
    from dataclasses import replace

    broker = env.start(first_init=True)
    env.api.outcomes.append({"sent": None, "error_code": "injected_unknown"})
    order = _order(broker, env.strategy, env.feed, size=1, offset="open")
    call = env.api.place_calls[-1]

    def observe(active):
        marker = env.state().pending.get(call.marker_id)
        return {
            "queued_outcomes": len(env.api.outcomes),
            "place_calls": len(env.api.place_calls),
            "cancel_calls": len(env.api.cancel_calls),
            "blocked": active.direct_writes_blocked(),
            "marker_status": marker["status"],
            "send_outcome": marker.get("facts", {}).get("send_outcome"),
        }

    sent = observe(broker)
    sent["order_status"] = bt.Order.Status[order.status]
    sent["outcome_unknown"] = order.info.get("outcome_unknown")
    sent["durable_before_send"] = call.durable_before_send
    second = _order(broker, env.strategy, env.feed, size=1, offset="open")
    blocked = observe(broker)
    blocked["second_status"] = bt.Order.Status[second.status]
    blocked["second_error"] = second.info.get("error_code")
    broker.stop()
    stopped = observe(broker)
    stopped["summary"] = broker.get_shutdown_summary()

    read_facts = env.api.direct_account_facts

    def incomplete_order_query(exchange_name, **sections):
        return replace(read_facts(exchange_name, **sections), orders=None)

    env.api.direct_account_facts = incomplete_order_query
    restarted = env.start()
    recovered = observe(restarted)
    recovered["unknown_markers"] = restarted.get_direct_reconcile_report()["unknown_markers"]
    recovered["marker_id"] = call.marker_id
    third = _order(restarted, env.strategy, env.feed, size=1, offset="open")
    recovered["third_error"] = third.info.get("error_code")
    recovered["place_calls_after_retry"] = len(env.api.place_calls)
    restarted.stop()
    final = observe(restarted)
    final["summary"] = restarted.get_shutdown_summary()
    return {"sent": sent, "blocked": blocked, "stopped": stopped,
            "recovered": recovered, "final": final}


def _scenario_stop_and_summary(env):
    """A proven clean stop: the shutdown summary and the final files."""
    broker = env.start(first_init=True)
    order = _order(broker, env.strategy, env.feed, size=1, offset="open")
    _accept(env, broker, order, "3001")
    env.api.push(trade_event("T1", sys_id="3001", qty=1, price=3500.0))
    broker.next()
    broker.stop()  # writes the shutdown summary and the state files
    return broker, [order]


def _scenario_reconnect_recovery(env):
    """Crash after a fill; a restarted broker reconciles from the account."""
    broker = env.start(first_init=True)
    order = _order(broker, env.strategy, env.feed, size=1, offset="open")
    _accept(env, broker, order, "4001")
    env.api.push(trade_event("T1", sys_id="4001", qty=1, price=3500.0))
    broker.next()
    # simulate the process death: no cancels, no snapshot, lock released
    from tests.unit.brokers.direct._fakes import crash

    crash(broker)
    env.brokers.remove(broker)
    # a restarted broker on the same strategy dir reconciles the same fill
    from tests.unit.brokers.direct._fakes import position

    env.api.positions = [position("long", 1)]
    env.api.active_orders = []
    restarted = env.start()
    restarted.next()
    return restarted, [order]


SCENARIOS = {}


def register(name):
    def deco(fn):
        SCENARIOS[name] = fn
        return fn

    return deco


@register("open_partial_reject_duplicate")
def _s1(env):
    return _scenario_open_partial_reject_duplicate(env)


@register("cancel")
def _s2(env):
    return _scenario_cancel(env)


@register("unknown_send_and_stop")
def _s3(env):
    return _scenario_unknown_and_stop(env)


@register("stop_and_summary")
def _s4(env):
    return _scenario_stop_and_summary(env)


@register("reconnect_recovery")
def _s5(env):
    return _scenario_reconnect_recovery(env)


def capture(env, broker, orders):
    shutdown = None
    get_summary = getattr(broker, "get_shutdown_summary", None)
    if callable(get_summary):
        try:
            shutdown = json.loads(json.dumps(get_summary(), sort_keys=True))
        except Exception:
            shutdown = None
    snapshot = {
        "orders": [
            {
                "ref": o.ref,
                "status": bt.Order.Status[o.status],
                "local_seq": o.info.get("local_seq"),
                "executed_size": float(o.executed.size or 0),
                "error_code": o.info.get("error_code"),
            }
            for o in orders
        ],
        "notifications": last_status(drain(broker)),
        "positions": {
            "net_size": float(getattr(broker.getposition(env.feed), "size", 0) or 0)
        },
        "shutdown_summary": shutdown,
        "state_snapshot": json.loads(
            json.dumps(env.state().snapshot.read(), sort_keys=True)
        ),
        "pending_markers": json.loads(
            json.dumps(
                {
                    k: {
                        "status": m.get("status"),
                        "local_seq": m.get("local_seq"),
                        "bt_ref": m.get("bt_ref"),
                        "order_sys_id": (m.get("facts") or {}).get("order_sys_id"),
                    }
                    for k, m in (
                        env.state().pending._read_all()
                        if hasattr(env.state().pending, "_read_all")
                        else {}
                    ).items()
                },
                sort_keys=True,
            )
        ),
        "place_calls": [
            {
                "marker_status": None,
                "summary_local_seq": (c.summary or {}).get("local_seq"),
                "request_symbol": c.request.symbol,
                "request_side": c.request.side.value.lower(),
                "request_qty": str(c.request.quantity),
                "request_price": str(c.request.price),
                "request_offset": c.request.offset,
            }
            for c in env.api.place_calls
        ],
    }
    return snapshot


def main() -> int:
    out_path = Path(
        sys.argv[1] if len(sys.argv) > 1
        else REPO / "tests/iter77/goldens/direct/i77_04_direct_golden.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Each scenario runs in a fresh interpreter so the process-global order
    # ref counter starts identically for every frozen golden.
    import subprocess
    import sys as _sys

    goldens = {}
    for name in SCENARIOS:
        code = (
            "import json,sys;"
            f"sys.path.insert(0, {str(REPO)!r});"
            "from tests.iter77.tools import i77_04_capture_direct_golden as cap;"
            "import tempfile;"
            "from pathlib import Path;"
            "from tests.unit.brokers.direct._fakes import Env;"
            f"scenario = cap.SCENARIOS[{name!r}];"
            "tmp = Path(tempfile.mkdtemp(prefix='i77_04_cap_'));"
            "env = Env(tmp);"
            "broker, orders = scenario(env);"
            "snap = cap.capture(env, broker, orders);"
            "env.close();"
            "print(json.dumps(snap, sort_keys=True))"
        )
        result = subprocess.run(
            [_sys.executable, "-c", code],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"scenario {name} failed: {result.stderr[-2000:]}")
        goldens[name] = json.loads(result.stdout.strip().splitlines()[-1])

    out_path.write_text(
        json.dumps(goldens, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(goldens)} scenario goldens to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
