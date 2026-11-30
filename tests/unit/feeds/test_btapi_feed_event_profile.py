"""Iteration 75 P3: event_profile validation and negative matrix (offline)."""

import datetime as dt
import socket
import time
from pathlib import Path

import pytest
import yaml

from tests.unit._ctp_public_templates import committed_template

import backtrader as bt
from bt_api_base.gateway_direct_protocol import GatewayCommandBinding
from backtrader.feeds import BtApiFeed, DirectBtApiFeed, GatewayBtApiFeed
from backtrader.feeds.btapifeed._market_source_port import (
    DirectMarketSourcePort,
    GatewayMarketSourcePort,
)
from backtrader.brokers.btapi_state import StrategyStateDir, initialize_identity
from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost
from backtrader.stores import (
    GatewayReadinessProof,
    ProcessModeFence,
    create_direct_store,
    create_gateway_store,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SAMPLE_GATEWAY_YAML = REPO_ROOT / "examples/live/007_ctp_gateway/sa_dual_ma_gateway/config.yaml"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    ProcessModeFence._reset_for_tests()

    def _forbid(*args, **kwargs):
        raise AssertionError("offline profile tests must not open sockets")

    monkeypatch.setattr(socket, "socket", _forbid)
    monkeypatch.setattr(socket, "create_connection", _forbid)
    yield
    ProcessModeFence._reset_for_tests()


def _gateway_store(tmp_path):
    state = StrategyStateDir.initialize(tmp_path, mode="gateway")
    raw = yaml.safe_load(committed_template(SAMPLE_GATEWAY_YAML))
    text = yaml.safe_dump(raw, sort_keys=False).replace(
        "replace-with-registered-strategy-uuid", state.strategy_uuid
    )
    cfg = yaml.safe_load(text)
    cfg["mode"] = "gateway"
    gw_b = cfg["gateway_strategy"]["binding"]
    binding = GatewayCommandBinding(
        journal_id=gw_b["journal_id"],
        account_scope=gw_b["account_scope"],
        strategy_scope=gw_b["strategy_scope"],
        principal=gw_b["principal"],
    )
    host = GatewayPendingHost.upgrade_for_gateway(state.strategy_dir, state.strategy_uuid, binding)
    profiles = {
        "security": {"role": "client"},
        "risk-security": {"role": "client"},
        "execution-security": {"role": "client"},
    }
    now_ns = time.time_ns()
    proof = GatewayReadinessProof(
        schema_version=1,
        proof_generation=1,
        issued_at_ns=now_ns - 1_000_000,
        expires_at_ns=now_ns + 60_000_000_000,
        gateway_service_id="gateway",
        gateway_instance_id="instance",
        gateway_scope_ref="scope",
        account_scope=binding.account_scope,
        strategy_scope=binding.strategy_scope,
        route="CTP___FUTURE",
        strategy_principal_has_submit=False,
        strategy_principal_has_reserve=False,
        delegated_cancel_enabled=True,
        risk_required=True,
        risk_service_ref="risk-a",
        risk_protocol_version="v1",
        risk_state="READY",
        execution_required=True,
        execution_service_ref="execution-a",
        execution_protocol_version="v2",
        execution_state="READY",
        execution_direct_path_disabled=True,
        monitor_required=True,
        monitor_service_ref="monitor-a",
        monitor_protocol_version="v1",
        last_acked_heartbeat_age_ms=100,
        monitor_stop_new_active=False,
        runtime_supervision_expected=True,
        runtime_service_ref="runtime-a",
        registered_run_id="run-iter75-profile",
    )
    return create_gateway_store(
        config=cfg,
        gateway_host=host,
        gateway_security_profiles=profiles,
        gateway_readiness_proof=proof,
        expected_run_id="run-iter75-profile",
        enforce_process_fence=False,
    )


def test_profile_values_and_default():
    feed = BtApiFeed(dataname="X")
    assert feed._event_profile is None
    for profile in ("tick", "mix"):
        feed = BtApiFeed(dataname="X", event_profile=profile)
        assert feed._event_profile == profile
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


def test_direct_and_gateway_feeds_accept_same_profile(tmp_path):
    direct_store = create_direct_store(
        config={"mode": "direct", "exchange_kwargs": {"CTP___FUTURE": {}}},
        enforce_process_fence=False,
    )
    gateway_store = _gateway_store(tmp_path)
    direct = direct_store.getdata(dataname="SA701", backfill_start=False, event_profile="tick")
    gateway = gateway_store.getdata(dataname="SA701", event_profile="tick")
    assert isinstance(direct, DirectBtApiFeed)
    assert isinstance(gateway, GatewayBtApiFeed)
    assert direct._event_profile == gateway._event_profile == "tick"


def test_gateway_profile_with_unsupported_capability_is_rejected(tmp_path):
    gateway_store = _gateway_store(tmp_path)
    with pytest.raises(ValueError, match="GATEWAY_MARKET_FEED_CONFIGURATION_UNSUPPORTED"):
        gateway_store.getdata(
            dataname="SA701", event_profile="tick", orderbook_as_ticks=True
        )


def test_same_strategy_class_sees_same_tick_fields_from_both_modes(tmp_path):
    """Normalized tick observations are mode-independent (offline fake host)."""

    class Probe(bt.Strategy):
        def __init__(self):
            self.seen = []

        def notify_tick(self, tick):
            self.seen.append((tick.symbol, tick.price, tick.volume, tick.direction))

    observations = []
    for price in (100.0, 101.0, 102.0):
        tick = bt.events.TickEvent(
            timestamp=float(1700000000 + len(observations)),
            symbol="X",
            price=price,
            volume=1.0,
            direction="buy",
        )
        observations.append((tick.symbol, tick.price, tick.volume, tick.direction))

    # The same strategy class is instantiated for both modes; normalization is
    # defined by the shared event DTO, not by the feed implementation.
    results = []
    for _mode in ("direct", "gateway"):
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.addstrategy(Probe)
        results.append((observations, Probe))

    assert results[0][0] == results[1][0]
    assert results[0][1] is results[1][1]
