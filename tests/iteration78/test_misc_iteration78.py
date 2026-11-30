import csv
import io
import pickle
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import backtrader as bt
from backtrader.btrun.btrun import parse_args
from backtrader.notifications.adapters import WECOM_APP_SPEC, WecomAppDriver
from backtrader.notifications.channels import Attempt, Notification
from backtrader.notifications.config import DEFAULT_OPTIONS
from backtrader.notifications.core import Notifier
from backtrader.notifications.transport import HttpResponse
from backtrader.utils.dateintern import num2date, tzparse


class BlockingDriver:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()

    def deliver(self, notification, timeout):
        self.calls.append(notification.text)
        if notification.text == "inflight":
            self.started.set()
            assert self.release.wait(3)
        return Attempt(True)


def _notifier(driver):
    options = {**DEFAULT_OPTIONS, "log_events": False, "max_retries": 0}
    return Notifier(
        [{"name": "fake", "spec": SimpleNamespace(rate_limit=None), "driver": driver}],
        options,
        None,
        None,
    )


def test_shutdown_waits_for_live_worker_and_never_replays_inflight():
    driver = BlockingDriver()
    notifier = _notifier(driver)
    try:
        notifier.enqueue(Notification(text="inflight"))
        assert driver.started.wait(1)
        notifier.enqueue(Notification(text="queued"))
        before = time.monotonic()
        assert notifier.drain_and_deliver(timeout=0.15) == 0
        assert time.monotonic() - before < 0.8
        runtime = notifier.find_instance("fake")
        assert runtime._worker.is_alive()
        assert runtime._inflight.text == "inflight"
        assert driver.calls == ["inflight"]
        driver.release.set()
        runtime._worker.join(1)
        assert not runtime._worker.is_alive()
        assert notifier.drain_and_deliver(timeout=1) == 1
        assert driver.calls == ["inflight", "queued"]
    finally:
        driver.release.set()
        notifier.stop(1)


def test_shutdown_can_deliver_queue_when_worker_finishes_before_deadline():
    driver = BlockingDriver()
    notifier = _notifier(driver)
    try:
        notifier.enqueue(Notification(text="inflight"))
        assert driver.started.wait(1)
        notifier.enqueue(Notification(text="queued"))
        timer = threading.Timer(1.1, driver.release.set)
        timer.start()
        try:
            assert notifier.drain_and_deliver(timeout=2) == 1
        finally:
            timer.cancel()
        assert driver.calls == ["inflight", "queued"]
    finally:
        driver.release.set()
        notifier.stop(1)


def test_concurrent_shutdown_drains_do_not_race_each_other():
    driver = BlockingDriver()
    notifier = _notifier(driver)
    try:
        notifier.enqueue(Notification(text="inflight"))
        assert driver.started.wait(1)
        notifier.enqueue(Notification(text="queued"))
        outcomes = []
        workers = [
            threading.Thread(target=lambda: outcomes.append(notifier.drain_and_deliver(2)))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        assert notifier.find_instance("fake")._stop.wait(1)
        driver.release.set()
        for worker in workers:
            worker.join(3)
            assert not worker.is_alive()
        assert sum(outcomes) == 1
        assert driver.calls == ["inflight", "queued"]
    finally:
        driver.release.set()
        notifier.stop(1)


def test_dead_worker_unknown_inflight_is_not_replayed_or_overwritten():
    driver = BlockingDriver()
    notifier = _notifier(driver)
    runtime = notifier.find_instance("fake")
    runtime.stop(1)
    runtime._inflight = Notification(text="outcome unknown")
    runtime._handoff = Notification(text="known unsent")
    assert notifier.drain_and_deliver(1) == 0
    assert driver.calls == []
    assert runtime._inflight.text == "outcome unknown"
    assert runtime._handoff.text == "known unsent"


class FakeTransport:
    def __init__(self, body):
        self.body = body
        self.calls = 0

    def send(self, request):
        self.calls += 1
        body = b'{"errcode":0,"access_token":"fake"}' if self.calls == 1 else self.body
        return HttpResponse(200, body=body)


@pytest.mark.parametrize(
    "body,ok",
    [
        (b'{"errcode":0}', True),
        (b"", False),
        (b"<html>bad gateway</html>", False),
        (b"[]", False),
        (b"{}", False),
        (b'{"errcode":false}', False),
        (b'{"errcode":"0"}', False),
        (b'{"errcode":0.0}', False),
        (b'{"errcode":45009,"errmsg":"busy"}', False),
    ],
)
def test_wecom_send_requires_explicit_integer_success(body, ok):
    transport = FakeTransport(body)
    driver = WecomAppDriver(
        WECOM_APP_SPEC, dict(corpid="fake", corpsecret="fake", agentid=1, touser="fake"), transport
    )
    assert driver.deliver(Notification(text="synthetic")).ok is ok
    assert transport.calls == 2


@pytest.mark.parametrize(
    "tz, expected",
    [
        (timezone.utc, timedelta(0)),
        (timezone(timedelta(hours=5, minutes=30)), timedelta(hours=5, minutes=30)),
        (ZoneInfo("America/New_York"), timedelta(hours=-5)),
        ("America/New_York", timedelta(hours=-5)),
    ],
)
def test_timezone_conversion_supports_immutable_tzinfo(tz, expected):
    zone = tzparse(tz)
    assert zone.localize(datetime(2024, 1, 2, 12)).utcoffset() == expected
    instant = datetime(2024, 1, 2, 17, tzinfo=timezone.utc)
    assert instant.astimezone(zone).utcoffset() == expected


@pytest.mark.parametrize(
    "tz", [timezone.utc, timezone(timedelta(hours=5, minutes=30)), ZoneInfo("America/New_York")]
)
def test_adapted_timezone_pickle_round_trip_preserves_localize_and_dst(tz):
    restored = pickle.loads(pickle.dumps(tzparse(tz)))
    for dt in (datetime(2024, 1, 2, 12), datetime(2024, 7, 2, 12)):
        assert restored.localize(dt).utcoffset() == dt.replace(tzinfo=tz).utcoffset()
        instant = dt.replace(tzinfo=timezone.utc)
        assert instant.astimezone(restored).utcoffset() == instant.astimezone(tz).utcoffset()


class _OptStrategy(bt.Strategy):
    params = (("window", 1),)


def test_timezone_wrapper_survives_real_multiprocess_optimization():
    frame = pd.DataFrame(
        {"open": [1, 1], "high": [1, 1], "low": [1, 1], "close": [1, 1], "volume": [1, 1]},
        index=[datetime(2024, 1, 2, 14, 30), datetime(2024, 7, 2, 13, 30)],
    )
    feed = bt.feeds.PandasData(
        dataname=frame, tz=ZoneInfo("America/New_York"), tzinput=timezone.utc
    )
    cerebro = bt.Cerebro(stdstats=False, maxcpus=2)
    cerebro.adddata(feed)
    cerebro.optstrategy(_OptStrategy, window=[1, 2])
    results = cerebro.run()
    assert sorted(run[0].p.window for run in results) == [1, 2]


@pytest.mark.parametrize("tzinput", [ZoneInfo("America/New_York"), "America/New_York"])
def test_real_feed_tzinput_preserves_winter_and_summer_dst(tzinput):
    frame = pd.DataFrame(
        {"open": [1, 1], "high": [1, 1], "low": [1, 1], "close": [1, 1], "volume": [1, 1]},
        index=[datetime(2024, 1, 2, 9, 30), datetime(2024, 7, 2, 9, 30)],
    )
    feed = bt.feeds.PandasData(dataname=frame, tzinput=tzinput, tz=timezone.utc)
    observed = []

    class Collect(bt.Strategy):
        def next(self):
            observed.append(num2date(self.data.datetime[0]))

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(feed)
    cerebro.addstrategy(Collect)
    cerebro.run()
    assert observed == [datetime(2024, 1, 2, 14, 30), datetime(2024, 7, 2, 13, 30)]


@pytest.mark.parametrize(
    "tz, expected",
    [
        (timezone.utc, [datetime(2024, 1, 2, 14, 30), datetime(2024, 7, 2, 13, 30)]),
        (
            timezone(timedelta(hours=5, minutes=30)),
            [datetime(2024, 1, 2, 20), datetime(2024, 7, 2, 19)],
        ),
        (ZoneInfo("America/New_York"), [datetime(2024, 1, 2, 9, 30), datetime(2024, 7, 2, 9, 30)]),
        ("America/New_York", [datetime(2024, 1, 2, 9, 30), datetime(2024, 7, 2, 9, 30)]),
    ],
)
def test_real_feed_timezone_output(tz, expected):
    frame = pd.DataFrame(
        {"open": [1, 1], "high": [1, 1], "low": [1, 1], "close": [1, 1], "volume": [1, 1]},
        index=[datetime(2024, 1, 2, 14, 30), datetime(2024, 7, 2, 13, 30)],
    )
    feed = bt.feeds.PandasData(dataname=frame, tz=tz)
    observed = []

    class Collect(bt.Strategy):
        def next(self):
            observed.append(self.data.datetime.datetime(0))

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(feed)
    cerebro.addstrategy(Collect)
    cerebro.run()
    assert observed == expected


def test_btrun_string_and_list_parse_with_quoted_and_empty_paths(monkeypatch):
    assert parse_args('--data "space path.csv"').data == ["space path.csv"]
    assert parse_args(["--data", "space path.csv"]).data == ["space path.csv"]
    assert parse_args('--data ""').data == [""]
    monkeypatch.setattr("sys.argv", ["btrun", "--data", "default.csv"])
    assert parse_args().data == ["default.csv"]


def test_writer_csv_fields_round_trip_with_delimiters_quotes_and_newlines():
    output = io.StringIO(newline="")
    writer = bt.WriterFile(out=output, csv=True, csv_counter=False)
    writer.addheaders(["name", "value"])
    writer.start()
    fields = ['A,"B"\nC\rD', "1,2"]
    writer.addvalues(fields)
    writer.next()
    writer.stop()
    rows = list(csv.reader(io.StringIO(output.getvalue(), newline="")))
    # Visual separator is a pre-existing non-CSV heading.
    assert rows[1:] == [["name", "value"], fields]
    assert output.getvalue().splitlines()[0].startswith("=")


def test_writer_real_feed_name_round_trip():
    out = io.StringIO(newline="")
    c = bt.Cerebro(stdstats=False)
    frame = pd.DataFrame(
        {"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]},
        index=[datetime(2024, 1, 1)],
    )
    c.adddata(bt.feeds.PandasData(dataname=frame), name='A,"B"\nC')
    c.addwriter(bt.WriterFile, csv=True, out=out, close_out=False)
    c.run()
    rows = list(csv.reader(io.StringIO(out.getvalue(), newline="")))
    assert rows[1][1] == 'A,"B"\nC'
    assert rows[2][1] == 'A,"B"\nC'
    assert len(rows[1]) == len(rows[2])
