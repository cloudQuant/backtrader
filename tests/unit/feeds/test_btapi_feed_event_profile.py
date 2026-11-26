"""Iteration 75 P3: event_profile validation and negative matrix (offline)."""

import datetime as dt
import socket

import pytest

import backtrader as bt
from backtrader.feeds import BtApiFeed
from backtrader.feeds._market_source_port import (
    DirectMarketSourcePort,
    GatewayMarketSourcePort,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _forbid(*args, **kwargs):
        raise AssertionError("offline profile tests must not open sockets")

    monkeypatch.setattr(socket, "socket", _forbid)
    monkeypatch.setattr(socket, "create_connection", _forbid)


def test_profile_values_and_default():
    feed = BtApiFeed(dataname="X")
    assert feed._iter75_event_profile is None
    for profile in ("tick", "mix"):
        feed = BtApiFeed(dataname="X", event_profile=profile)
        assert feed._iter75_event_profile == profile
    with pytest.raises(ValueError, match="event_profile"):
        BtApiFeed(dataname="X", event_profile="live")


def test_tick_profile_suppresses_line_publish():
    feed = BtApiFeed(dataname="X", event_profile="tick")
    bar = {
        "datetime": dt.datetime(2026, 1, 1, 0, 1),
        "open": 1.0,
        "high": 2.0,
        "low": 0.5,
        "close": 1.5,
        "volume": 1.0,
        "openinterest": 0.0,
        "bar_final": True,
    }
    assert feed._publish_bar(dict(bar)) is False
    assert len(feed) == 0


def test_gateway_port_capability_negative_matrix():
    gateway = GatewayMarketSourcePort()
    assert gateway.supports_backfill is False
    assert gateway.supports_orderbook_as_ticks is False
    assert gateway.supports_cohort_mode is False
    assert gateway.poll_live_bar(store=None, dataname="X") is None
    direct = DirectMarketSourcePort()
    assert direct.supports_backfill is True
    assert direct.supports_orderbook_as_ticks is True
    assert direct.supports_cohort_mode is True
    assert direct.poll_live_bar(store=None, dataname="X") is None
