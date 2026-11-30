"""Thread-safe public stop requests retain one-run lifecycle semantics."""

import datetime
import pickle
import threading

import pytest

import backtrader as bt


class _Feed(bt.feeds.DataBase):
    def __init__(self):
        super().__init__()
        self.starts = 0
        self.index = 0

    def start(self):
        super().start()
        self.starts += 1
        self.index = 0

    def _load(self):
        if self.index == 3:
            return False
        self.lines.datetime[0] = bt.date2num(
            datetime.datetime(2024, 1, 1) + datetime.timedelta(days=self.index)
        )
        for line in (self.lines.open, self.lines.high, self.lines.low, self.lines.close):
            line[0] = 10.0
        self.lines.volume[0] = 1
        self.lines.openinterest[0] = 0
        self.index += 1
        return True


class _Strategy(bt.Strategy):
    params = (("control", None),)

    def next(self):
        control = self.p.control
        control["bars"].append(len(self))
        if control.get("entered") is not None and len(self) == 1:
            control["entered"].set()
            if not control["release"].wait(5):
                raise RuntimeError("test did not release strategy")


def _engine(engine_type=bt.Cerebro):
    engine = engine_type(stdstats=False, preload=False, runonce=False)
    feed = _Feed()
    control = {"bars": []}
    engine.adddata(feed)
    engine.addstrategy(_Strategy, control=control)
    return engine, feed, control


def test_pre_run_request_is_consumed_once_before_resources_start(monkeypatch):
    engine, feed, control = _engine()
    original_start = engine.broker.start
    broker_starts = []

    def start_broker():
        broker_starts.append(True)
        return original_start()

    monkeypatch.setattr(engine.broker, "start", start_broker)
    assert not engine.is_running()
    engine.request_stop()
    engine.request_stop()
    assert engine.run() == []
    assert feed.starts == 0
    assert broker_starts == []
    assert not engine.is_running()
    assert len(engine.run()) == 1
    assert feed.starts == 1
    assert broker_starts == [True]
    assert control["bars"] == [1, 2, 3]


def test_empty_run_consumes_pre_run_request():
    engine = bt.Cerebro(stdstats=False, preload=False, runonce=False)
    engine.request_stop()
    assert engine.run() == []
    feed = _Feed()
    control = {"bars": []}
    engine.adddata(feed)
    engine.addstrategy(_Strategy, control=control)
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]


def test_rejected_run_arguments_consume_published_scope_request():
    engine, feed, control = _engine()
    engine.request_stop()
    with pytest.raises(RuntimeError, match="ITER75_CHANNEL_RUN_ENTRY_REMOVED"):
        engine.run(channel=True)
    assert not engine.is_running()
    assert feed.starts == 0
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]


def test_idle_runstop_remains_ignored_but_new_request_targets_next_run():
    engine, feed, control = _engine()
    engine.runstop()
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]
    engine.request_stop()
    assert engine.run() == []
    assert feed.starts == 1
    assert not engine.is_running()


@pytest.mark.parametrize("fail_after_open", [False, True])
def test_failed_scope_open_respects_pending_consumption_boundary(fail_after_open):
    class FailOnce(bt.Cerebro):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.fail = True

        def _begin_run(self):
            if self.fail:
                self.fail = False
                if fail_after_open:
                    super()._begin_run()
                raise RuntimeError("startup failed")
            return super()._begin_run()

    engine, feed, control = _engine(FailOnce)
    engine.request_stop()
    with pytest.raises(RuntimeError, match="startup failed"):
        engine.run()
    assert not engine.is_running()
    if not fail_after_open:
        assert engine.run() == []
        assert feed.starts == 0
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]


def test_request_during_open_scope_skips_startup():
    class Gate(bt.Cerebro):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.entered = threading.Event()
            self.release = threading.Event()

        def _begin_run(self):
            token = super()._begin_run()
            self.entered.set()
            if not self.release.wait(5):
                raise RuntimeError("test did not release startup")
            return token

    engine, feed, _control = _engine(Gate)
    result, errors = [], []

    def run():
        try:
            result.append(engine.run())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert engine.entered.wait(5)
        assert engine.is_running()
        engine.request_stop()
        engine.request_stop()
    finally:
        engine.release.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert result == [[]]
    assert feed.starts == 0
    assert not engine.is_running()


def test_running_request_stops_once_and_does_not_poison_next_run():
    engine, _feed, control = _engine()
    control.update(entered=threading.Event(), release=threading.Event())
    result, errors = [], []

    def run():
        try:
            result.append(engine.run())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert control["entered"].wait(5)
        assert engine.is_running()
        threads = [threading.Thread(target=engine.request_stop) for _ in range(8)]
        for caller in threads:
            caller.start()
        for caller in threads:
            caller.join(5)
            assert not caller.is_alive()
    finally:
        control["release"].set()
        thread.join(5)
    assert not thread.is_alive() and not errors and len(result) == 1
    assert control["bars"] == [1]
    assert not engine.is_running()
    control.update(bars=[], entered=None)
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]


def test_idle_scoped_callback_targets_only_first_run():
    engine, feed, control = _engine()
    request = engine.create_stop_request()
    assert request() is True
    assert request() is True
    assert engine.run() == []
    assert feed.starts == 0
    assert request() is False
    assert len(engine.run()) == 1
    assert control["bars"] == [1, 2, 3]


def test_unused_idle_callback_expires_after_no_data_or_failed_run():
    engine = bt.Cerebro(stdstats=False)
    request_empty = engine.create_stop_request()
    assert engine.run() == []
    assert request_empty() is False
    request_failed = engine.create_stop_request()
    with pytest.raises(RuntimeError, match="ITER75_CHANNEL_RUN_ENTRY_REMOVED"):
        engine.run(channel=True)
    assert request_failed() is False
    assert not engine._pending_stop


def test_scoped_callback_from_old_run_cannot_stop_new_active_run():
    engine, _feed, control = _engine()
    control.update(entered=threading.Event(), release=threading.Event())
    outcomes, errors = [], []

    def run():
        try:
            outcomes.append(engine.run())
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=run)
    first.start()
    try:
        assert control["entered"].wait(5)
        stale_request = engine.create_stop_request()
    finally:
        control["release"].set()
        first.join(5)
    assert not first.is_alive() and not errors
    assert stale_request() is False

    control.update(bars=[], entered=threading.Event(), release=threading.Event())
    second = threading.Thread(target=run)
    second.start()
    try:
        assert control["entered"].wait(5)
        assert engine.is_running()
        assert stale_request() is False
    finally:
        control["release"].set()
        second.join(5)
    assert not second.is_alive() and not errors and len(outcomes) == 2
    assert control["bars"] == [1, 2, 3]


def test_active_scoped_callback_can_stop_from_another_thread():
    engine, _feed, control = _engine()
    control.update(entered=threading.Event(), release=threading.Event())
    outcomes, errors, accepted = [], [], []

    def run():
        try:
            outcomes.append(engine.run())
        except BaseException as exc:
            errors.append(exc)

    runner = threading.Thread(target=run)
    runner.start()
    try:
        assert control["entered"].wait(5)
        request = engine.create_stop_request()
        caller = threading.Thread(target=lambda: accepted.append(request()))
        caller.start()
        caller.join(5)
        assert not caller.is_alive()
    finally:
        control["release"].set()
        runner.join(5)
    assert not runner.is_alive() and not errors and len(outcomes) == 1
    assert accepted == [True]
    assert control["bars"] == [1]
    assert request() is False


def test_request_stop_prevents_later_sequential_optimization_groups():
    starts = []

    class Optimized(bt.Strategy):
        params = (("variant", 0), ("starts", None))

        def start(self):
            self.p.starts.append(self.p.variant)

        def next(self):
            self.cerebro.request_stop()

    engine = bt.Cerebro(stdstats=False, preload=False, runonce=False, maxcpus=1)
    engine.adddata(_Feed())
    engine.optstrategy(Optimized, variant=[1, 2, 3], starts=[starts])
    results = engine.run()
    assert starts == [1]
    assert len(results) == 1
    assert not engine.is_running()


def test_pickle_preserves_idle_pending_but_not_active_scope_stop():
    engine = bt.Cerebro(stdstats=False)
    engine.request_stop()
    clone = pickle.loads(pickle.dumps(engine))
    assert not clone.is_running()
    assert clone.run() == []
    assert not clone._pending_stop
    assert engine._pending_stop

    token = engine._open_run_scope()
    try:
        engine.request_stop()
        active_clone = pickle.loads(pickle.dumps(engine))
        assert not active_clone.is_running()
        assert not active_clone._pending_stop
        assert not active_clone._event_stop
        assert engine.is_running()
    finally:
        engine._end_run(token)


def test_old_pickle_state_without_pending_field_is_supported():
    engine = bt.Cerebro(stdstats=False)
    state = engine.__getstate__()
    state.pop("_pending_stop")
    state.pop("_public_stop_requested")
    restored = object.__new__(bt.Cerebro)
    restored.__setstate__(state)
    assert not restored.is_running()
    restored.request_stop()
    assert restored.run() == []
    assert not restored._pending_stop
