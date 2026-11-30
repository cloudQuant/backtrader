"""Targeted, offline regressions for iteration 78 Feed ownership fixes."""
from dataclasses import fields
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import backtrader as bt
from backtrader.errors import BtApiStoreError
from backtrader.feeds.btapifeed._btapi_feed_health import _bar_health_failure
from backtrader.feeds.btapifeed.base_btapi_feed import BtApiFeed
from backtrader.feeds.btapifeed.barrier import (
    BarBarrierPolicy, BarBarrierReason, BarEvidence, BarLeg, ClockMapping,
    MultiLegBarBarrier,
)
from backtrader.feeds.btapifeed.replay_btapi_feed import ReplayBtApiFeed
from backtrader.stores.btapistore.btapistore import BtApiStore
from backtrader.stores.btapistore.store_event_dispatch import dispatch_store_sdk_events_locked

UTC = timezone.utc


def _dispatch(store, events):
    dispatch_store_sdk_events_locked(
        store, "CTP___FUTURE", events, error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiStoreError,
        event_header=lambda e, **kw: (e["kind"], e["symbol"]),
    )


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
def test_bar_health_is_not_overwritten_by_later_recovery(raw, recovered):
    store = BtApiStore(config={"exchange_kwargs": {"CTP___FUTURE": {}}},
                       autostart=False, preserve_raw_bars=raw)
    store._subscribed_datanames.add("SA")
    base = dict(kind="bar", symbol="SA", bar_final=True, open=1, high=2,
                low=1, volume=1, received_monotonic_ns=1, clock_domain_id="test")
    bad = dict(base, close=1, timestamp="2026-01-01T09:00:00Z", stale=True,
               continuity_status="gap", sequence=1)
    good = dict(base, close=2, timestamp="2026-01-01T09:01:00Z", stale=False,
                continuity_status="recovered", snapshot_or_delta="snapshot", sequence=2)
    _dispatch(store, [bad, good] if recovered else [bad])
    queued = store._live_bar_queue.get("SA")
    assert _bar_health_failure(queued[0]) is not None
    assert store.is_stream_ready("SA") is recovered
    feed = BtApiFeed(dataname="SA", timeframe=bt.TimeFrame.Minutes, backfill_start=False)
    feed.setenvironment(bt.Cerebro())
    feed._start()
    feed.store = store
    try:
        assert feed.load() is not True
        assert len(feed) == 0
        if recovered:
            assert store.is_stream_ready("SA") is True
            assert feed.load() is True
            assert feed.close[0] == 2.0
            assert feed._continuity_degraded is False
        else:
            assert store.is_stream_ready("SA") is False
    finally:
        feed.stop()


@pytest.mark.parametrize("raw", [False, True])
def test_recovery_does_not_clear_local_queue_overflow(raw):
    store = BtApiStore(config={"exchange_kwargs": {"CTP___FUTURE": {}},
                              "live_bar_queue_size": 1}, autostart=False,
                       preserve_raw_bars=raw)
    store._subscribed_datanames.add("SA")
    base = dict(kind="bar", symbol="SA", bar_final=True, open=1, high=1,
                low=1, close=1, volume=1, received_monotonic_ns=1,
                clock_domain_id="test")
    one = dict(base, timestamp="2026-01-01T09:00:00Z", stale=False,
               continuity_status="continuous", sequence=1)
    two = dict(base, timestamp="2026-01-01T09:01:00Z", stale=False,
               continuity_status="recovered", snapshot_or_delta="snapshot", sequence=2)
    _dispatch(store, [one, two])
    assert store._live_bar_queue.stale_reason("SA") == "store_live_bar_queue_overflow"
    assert store.is_stream_ready("SA") is False


def _clock():
    return ClockMapping(mapping_id="offline-clock", wall_utc_at_anchor=datetime(2026, 9, 10, 1, tzinfo=UTC),
                        mono_ns_at_anchor=0, clock_domain_id="offline", connection_generation=7,
                        source="offline-test-anchor", error_bound_ns=0,
                        valid_until_mono_ns=10**18, rules_hash="rules-v1", synthetic=True)


def _bar(symbol, seal, **overrides):
    end = datetime(2026, 9, 10, 1, tzinfo=UTC)
    values = dict(symbol=symbol, exchange="CZCE", bucket_start=end-timedelta(minutes=1),
                  bucket_end=end, available_at=end+timedelta(seconds=seal),
                  seal_received_mono=seal, trading_day="20260910", generation=7,
                  session_segment="day-1", rules_hash="rules-v1", quality="GOOD",
                  volume_complete=True, first_ingest_seq=int(seal*100),
                  last_ingest_seq=int(seal*100), quote_cutoff_seq=int(seal*100)+5,
                  bar_id=f"{symbol}-{seal}", bar_sequence=int(seal*100),
                  open=10.0, high=11.0, low=9.0, close=10.0, volume=1.0,
                  clock_domain="offline", clock_mode="replay", complete=True,
                  candidate_id="candidate-v1", watermark=end+timedelta(seconds=seal),
                  seal_received_at=end+timedelta(seconds=seal), trade_count=1,
                  clock_mapping=_clock())
    values.update(overrides)
    return BarEvidence(**values)


def _barrier():
    return MultiLegBarBarrier(expected_legs=[BarLeg(x, "CZCE") for x in ("F", "C", "P")],
                              candidate_id="candidate-v1",
                              policy=BarBarrierPolicy(timeframe_seconds=60, timeout_seconds=2))


@pytest.mark.parametrize("as_mapping", [False, True])
@pytest.mark.parametrize("bad_leg", [0, 1, 2])
@pytest.mark.parametrize("field,value", [("open", 8.0), ("open", 12.0),
                                         ("close", 8.0), ("close", 12.0)])
def test_invalid_bar_never_yields_a_ready_decision(as_mapping, bad_leg, field, value):
    barrier = _barrier()
    results = []
    for i, symbol in enumerate(("F", "C", "P")):
        bar = _bar(symbol, (i + 1) / 2, **({field: value} if i == bad_leg else {}))
        results.append(barrier.ingest({f.name: getattr(bar, f.name) for f in fields(bar)} if as_mapping else bar))
    assert results[bad_leg].reason == BarBarrierReason.INVALID_BAR
    assert not any(result.ready for result in results)


@pytest.mark.parametrize("as_mapping", [False, True])
def test_bar_prices_equal_to_range_boundary_are_valid(as_mapping):
    barrier = _barrier()
    for i, symbol in enumerate(("F", "C", "P")):
        bar = _bar(symbol, (i+1)/2, open=9.0, close=11.0)
        result = barrier.ingest({f.name: getattr(bar, f.name) for f in fields(bar)} if as_mapping else bar)
    assert result.reason == BarBarrierReason.READY
    assert result.decision_input.bars["F"].close == 11.0


def _replay_port(semantics="delta"):
    from bt_api_py.replay_market_contracts import (
        MarketInstrumentKey, ReplayMarketMode, ReplayMarketPollStatus,
        ReplayMarketTickEvent, ReplayMarketTickPollResult, ReplayVolumeSemantics,
    )
    market_key = MarketInstrumentKey("ctp", "CZCE", "demo", "future", "SA701", "SA701")
    class Source:
        replay_mode = ReplayMarketMode.REPLAY
        replay_source_ref = "test-source"
        replay_epoch = "epoch-1"
        instrument = market_key
        def __init__(self): self.n = 0
        def start_replay(self, symbol): pass
        def close_replay(self, symbol): pass
        def poll_replay_tick(self, symbol):
            self.n += 1
            if self.n <= 2:
                kw = (dict(delta_volume=float(self.n)) if semantics == "delta" else
                      dict(cumulative_volume=float(self.n)) if semantics == "cumulative" else {})
                event = ReplayMarketTickEvent(mode=self.replay_mode, source_ref=self.replay_source_ref,
                    replay_epoch=self.replay_epoch, instrument=self.instrument,
                    event_time_utc=datetime(2026, 1, 1, 9, 0, self.n, tzinfo=UTC),
                    sequence=self.n, last_price=100.0+self.n,
                    volume_semantics=ReplayVolumeSemantics(semantics), **kw)
                return ReplayMarketTickPollResult(status=ReplayMarketPollStatus.EVENT, event=event)
            return ReplayMarketTickPollResult(status=ReplayMarketPollStatus.EOF,
                final_event_time_watermark_utc=datetime(2026, 1, 1, 9, 1, tzinfo=UTC))
    return Source()


def test_replay_defaults_to_ticks_and_preserves_delta_volume():
    feed = ReplayBtApiFeed(dataname="SA701", replay_market_tick_port=_replay_port())
    assert (feed._timeframe, feed._compression) == (bt.TimeFrame.Ticks, 1)
    class Capture(bt.Strategy):
        def __init__(self): self.rows = []
        def next(self): self.rows.append((self.data.close[0], self.data.volume[0]))
    cerebro = bt.Cerebro()
    cerebro.adddata(feed)
    cerebro.addstrategy(Capture)
    assert cerebro.run()[0].rows == [(101.0, 1.0), (102.0, 2.0)]
    assert feed.replay_exhausted


@pytest.mark.parametrize("timeframe,compression", [(bt.TimeFrame.Minutes, 1),
                                                    (bt.TimeFrame.Ticks, 2),
                                                    (bt.TimeFrame.Days, 1)])
def test_replay_refuses_mislabelled_periods(timeframe, compression):
    with pytest.raises(ValueError, match="only supports"):
        ReplayBtApiFeed(dataname="SA701", replay_market_tick_port=_replay_port(),
                        timeframe=timeframe, compression=compression)


@pytest.mark.parametrize("semantics", ["cumulative", "unknown"])
def test_replay_refuses_non_delta_volume(semantics):
    feed = ReplayBtApiFeed(dataname="SA701", replay_market_tick_port=_replay_port(semantics))
    cerebro = bt.Cerebro()
    cerebro.adddata(feed)
    with pytest.raises(ValueError, match="delta-volume"):
        cerebro.run()


def test_direct_calendar_night_owner_closure_is_never_claimed_complete():
    class Store:
        _gateway_mode = False
        def __init__(self): self.asked = []
        def trading_calendar_query(self, route, **kwargs):
            day = kwargs["trading_day"]
            self.asked.append(day)
            windows = ()
            if day == date(2026, 11, 30):
                windows = (SimpleNamespace(start_utc=datetime(2026,11,27,13,tzinfo=UTC),
                           end_utc=datetime(2026,11,27,15,tzinfo=UTC),
                           window_id="monday-night", phase="trading"),)
            return SimpleNamespace(status="COMPLETE", reason="EXPLICIT_DATA", windows=windows,
                source_ids=("fixture",), calendar_ref="cal", publication_id="v1", content_sha256="x",
                coverage_status="COMPLETE", source_classification="fixture", environment="SIMULATION_ONLY",
                bound="NOT_BOUND", account_use="NOT_AUTHORIZED", trading_day_transition="NOT_PROVEN",
                version_sha256="x")
    feed = BtApiFeed(dataname="SA", backfill_start=False, calendar_route="route", calendar_venue="CZCE",
                     calendar_kind="future", calendar_product="SA", calendar_contract="SA701")
    store = Store()
    feed.store = store
    result = feed.trading_windows(datetime(2026,11,27,13,10,tzinfo=UTC), datetime(2026,11,27,14,tzinfo=UTC))
    assert store.asked == [date(2026,11,27)]
    assert result.status == "PARTIAL" and result.incomplete
    assert result.gaps[-1].reason == "CLOSURE_UNAVAILABLE"
    assert not result.windows


def test_replay_tick_feed_can_be_explicitly_resampled():
    feed = ReplayBtApiFeed(dataname="SA701", replay_market_tick_port=_replay_port())
    class Capture(bt.Strategy):
        def __init__(self): self.rows = []
        def next(self):
            self.rows.append((self.data.open[0], self.data.high[0], self.data.low[0],
                              self.data.close[0], self.data.volume[0]))
    cerebro = bt.Cerebro()
    cerebro.resampledata(feed, timeframe=bt.TimeFrame.Minutes, compression=1)
    cerebro.addstrategy(Capture)
    assert cerebro.run()[0].rows == [(101.0, 102.0, 101.0, 102.0, 3.0)]


@pytest.mark.parametrize("raw", [False, True])
def test_recovery_in_later_poll_does_not_requalify_earlier_bar(raw):
    store = BtApiStore(config={"exchange_kwargs": {"CTP___FUTURE": {}}},
                       autostart=False, preserve_raw_bars=raw)
    store._subscribed_datanames.add("SA")
    base = dict(kind="bar", symbol="SA", bar_final=True, open=1, high=2,
                low=1, volume=1, received_monotonic_ns=1, clock_domain_id="test")
    bad = dict(base, close=1, timestamp="2026-01-01T09:00:00Z", stale=True,
               continuity_status="gap", sequence=1)
    good = dict(base, close=2, timestamp="2026-01-01T09:01:00Z", stale=False,
                continuity_status="recovered", snapshot_or_delta="snapshot", sequence=2)
    _dispatch(store, [bad])
    assert not store.is_stream_ready("SA")
    _dispatch(store, [good])
    assert store.is_stream_ready("SA")
    queued = store._live_bar_queue.get("SA")
    assert _bar_health_failure(queued[0]) == "stale_source_bar"
    assert _bar_health_failure(queued[1]) is None


def test_gateway_calendar_range_does_not_accept_direct_declarations():
    feed = BtApiFeed(dataname="SA", backfill_start=False, calendar_route="route", calendar_venue="CZCE",
                     calendar_kind="future", calendar_product="SA", calendar_contract="SA701")
    feed.store = SimpleNamespace(_gateway_mode=True)
    expected = object()
    feed._gateway_calendar_windows = lambda scope, start, end: expected
    start, end = datetime(2026,11,27,13,tzinfo=UTC), datetime(2026,11,27,14,tzinfo=UTC)
    assert feed.trading_windows(start, end) is expected
    result = feed.trading_windows(start, end, simulation_closure=object(), range_policy=object())
    assert result.status == "UNKNOWN" and result.incomplete
