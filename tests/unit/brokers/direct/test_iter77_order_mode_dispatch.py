"""UNIT/FAKE: both Direct order sides retain their intent metadata."""

import pytest

pytest.importorskip("bt_api_py", reason="direct mode needs the bt_api_py SDK DTOs")

import backtrader as bt


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_direct_order_tags_explicit_offset_and_validity(env, side):
    broker = env.start(first_init=True)
    order = getattr(broker, side)(
        env.strategy,
        env.feed,
        1,
        price=3500,
        exectype=bt.Order.Limit,
        valid=bt.Order.DAY,
        offset="open",
    )
    assert order.status == bt.Order.Submitted
    assert order.info["valid_intent"] == {"kind": "day", "value": None}
    assert order.info["offset_explicit"] is True
    assert len(env.api.place_calls) == 1
