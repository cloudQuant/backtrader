from datetime import datetime, time, timezone
from io import StringIO
import math
import struct
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest
import backtrader as bt


def frame(dates, prices):
    return pd.DataFrame(
        {name: prices for name in ("open", "high", "low", "close")} | {"volume": [1] * len(prices)},
        index=pd.to_datetime(dates),
    )


class Capture(bt.Strategy):
    def __init__(self):
        self.rows = []

    def next(self):
        d = self.data
        self.rows.append(
            (
                d.datetime.datetime(),
                d.open[0],
                d.high[0],
                d.low[0],
                d.close[0],
                d.volume[0],
                d.openinterest[0],
            )
        )


def run(feed, **kw):
    c = bt.Cerebro(stdstats=False)
    c.adddata(feed)
    c.addstrategy(Capture)
    return c.run(**kw)[0].rows


@pytest.mark.parametrize("preload,runonce", [(True, True), (False, False)])
@pytest.mark.parametrize(
    "dates,expected",
    [
        (["2024-01-01", "2024-01-02"], [1, 2]),
        (["2024-01-01", "2024-01-03"], [1, 2, 3]),
        (["2024-01-01", "2024-01-04"], [1, 2, 3, 4]),
    ],
)
def test_calendar_days_strict_gap(preload, runonce, dates, expected):
    d = bt.feeds.PandasData(dataname=frame(dates, [100, 104]))
    d.addfilter(bt.filters.CalendarDays)
    rows = run(d, preload=preload, runonce=runonce)
    assert [r[0].day for r in rows] == expected
    assert [r[4] for r in rows] == [100] * (len(expected) - 1) + [104]


@pytest.mark.parametrize("registration", ["class", "instance", "parameter"])
def test_last_flush(registration):
    df = frame(["2024-01-01", "2024-01-02"], [1, 2])
    df["close"] = [1.2, 2.2]
    d = bt.feeds.PandasData(dataname=df)
    f = bt.filters.BarReplayerOpen(d)
    if registration == "class":
        d.addfilter(bt.filters.BarReplayerOpen)
    elif registration == "instance":
        d.addfilter(f)
    else:
        # A constructor-provided instance is already instantiated.
        d = bt.feeds.PandasData(dataname=df, filters=[f])
    assert run(d, preload=False, runonce=False)[-1][4] == 2.2


def test_filter_return_suppresses_following_filter():
    called = []

    class DeleteFirst(bt.Filter):
        def next(self, data):
            if len(data) == 1 and not called:
                called.append("removed")
                data.backwards()
                return True
            return False

    d = bt.feeds.PandasData(dataname=frame(["2024-01-01", "2024-01-02"], [1, 2]))
    d.addfilter(DeleteFirst)
    d.addfilter(lambda data: called.append(data.close[0]) or False)
    assert [x[4] for x in run(d, runonce=False)] == [2]
    assert called == ["removed", 2]


def test_rollover_retains_old_and_buffered_future():
    a = bt.feeds.PandasData(dataname=frame(["2024-01-01", "2024-01-02"], [10, 11]))
    b = bt.feeds.PandasData(dataname=frame(["2024-01-03", "2024-01-04"], [20, 21]))
    checks = []

    def check(x, y):
        checks.append((x.datetime.datetime(), y.datetime.datetime()))
        return True

    rows = run(
        bt.feeds.RollOver(a, b, checkdate=lambda dt, d: True, checkcondition=check), runonce=False
    )
    assert [x[4] for x in rows] == [10, 11, 20, 21]
    assert all(y <= x for x, y in checks)


def test_rollover_same_date_switch_and_missing_bar():
    a = bt.feeds.PandasData(
        dataname=frame(["2024-01-01", "2024-01-02", "2024-01-03"], [10, 11, 12])
    )
    b = bt.feeds.PandasData(dataname=frame(["2024-01-02", "2024-01-04"], [20, 21]))
    checks = []

    def check(x, y):
        checks.append((x.datetime.datetime(), y.datetime.datetime()))
        return True

    rows = run(
        bt.feeds.RollOver(a, b, checkdate=lambda dt, d: True, checkcondition=check), runonce=False
    )
    assert [x[4] for x in rows] == [10, 20, 21]
    assert all(y <= x for x, y in checks)


@pytest.mark.parametrize("nocase", [True, False])
def test_pandas_numeric_and_mixed_columns(nocase):
    df = pd.DataFrame(
        [[1, 2, 0.5, 1.5, 4]],
        columns=[0, "HIGH", 2, "Close", 4],
        index=pd.to_datetime(["2024-01-01"]),
    )
    d = bt.feeds.PandasData(
        dataname=df,
        nocase=nocase,
        open=0,
        high="high" if nocase else "HIGH",
        low=2,
        close="close" if nocase else "Close",
        volume=4,
    )
    assert run(d)[0][1:6] == (1, 2, 0.5, 1.5, 4)


@pytest.mark.parametrize(
    "filtered,preload", [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("nullvalue", [0, 123, float("nan")])
def test_csv_missing_openinterest(filtered, preload, nullvalue):
    d = csvfeed("09:30:00", nullvalue)
    if filtered:
        d.addfilter(lambda data: False)
    value = run(d, preload=preload, runonce=preload)[0][6]
    assert math.isnan(value) if math.isnan(nullvalue) else value == nullvalue


def csvfeed(tm, nullvalue=123):
    return bt.feeds.GenericCSVData(
        dataname=StringIO(
            "date,time,open,high,low,close,volume\n20240101," + tm + ",1,2,0.5,1.5,4\n"
        ),
        dtformat="%Y%m%d",
        tmformat="%H:%M:%S",
        datetime=0,
        time=1,
        open=2,
        high=3,
        low=4,
        close=5,
        volume=6,
        openinterest=-1,
        nullvalue=nullvalue,
        timeframe=bt.TimeFrame.Minutes,
    )


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("tm", ["24:00:00", "25:00:00", "23:60:00", "23:59:60"])
def test_invalid_csv_time(filtered, tm):
    d = csvfeed(tm)
    if filtered:
        d.addfilter(lambda data: False)
    with pytest.raises(ValueError):
        run(d, preload=False, runonce=False)


def test_valid_csv_time():
    assert run(csvfeed("23:59:59"), preload=False, runonce=False)[0][0] == datetime(
        2024, 1, 1, 23, 59, 59
    )


def test_vchart_factory_and_binary(tmp_path):
    factory = bt.feeds.VChartFeed(basepath=str(tmp_path))
    d = factory.getdata("010001", timeframe=bt.TimeFrame.Days)
    path = tmp_path / "RealServer" / "Data" / "01" / "0001" / "010001.fd"
    path.parent.mkdir(parents=True)
    path.write_bytes(struct.pack("IffffII", 2024 * 500 + 1 * 32 + 2, 1, 2, 0.5, 1.5, 4, 5))
    assert d.p.dataname == str(path)[:-3]
    assert run(d)[0][1:] == (1, 2, 0.5, 1.5, 4, 5)


def test_trading_calendar_post_close_weekend_holiday_early_and_timezone():
    from zoneinfo import ZoneInfo
    from backtrader.tradingcal import TradingCalendar

    cal = TradingCalendar(
        open=time(9),
        close=time(16),
        holidays=[datetime(2024, 1, 8).date()],
        earlydays=[(datetime(2024, 1, 5).date(), time(9), time(13))],
    )
    assert cal.schedule(datetime(2024, 1, 5, 12))[1] == datetime(2024, 1, 5, 13)
    assert cal.schedule(datetime(2024, 1, 5, 14)) == (
        datetime(2024, 1, 9, 9),
        datetime(2024, 1, 9, 16),
    )
    assert cal.schedule(datetime(2024, 1, 9, 13), ZoneInfo("America/New_York")) == (
        datetime(2024, 1, 9, 14),
        datetime(2024, 1, 9, 21),
    )


def test_pandas_calendar_post_close():
    class Stub:
        def schedule(self, start, end):
            days = pd.bdate_range(start.date(), end.date())
            return pd.DataFrame(
                {
                    "market_open": pd.to_datetime(days).tz_localize("UTC") + pd.Timedelta(hours=9),
                    "market_close": pd.to_datetime(days).tz_localize("UTC")
                    + pd.Timedelta(hours=16),
                },
                index=days,
            )

    cal = bt.PandasMarketCalendar(calendar=Stub())
    assert cal.schedule(datetime(2024, 1, 5, 17)) == (
        datetime(2024, 1, 8, 9),
        datetime(2024, 1, 8, 16),
    )


def test_crypto_bar_available_at_end_and_boundary():
    class Client:
        def get_trades(self, **kw):
            start = datetime(2024, 1, 1, tzinfo=timezone.utc)
            return pd.DataFrame(
                [
                    {
                        "trade_time": int(start.timestamp() * 1000) + s * 1000,
                        "trade_id": i,
                        "price": price,
                        "quantity": 1,
                    }
                    for i, (s, price) in enumerate([(0, 10), (40, 20), (60, 30)])
                ]
            )

    d = bt.feeds.CryptoHFTData(
        dataname="X",
        exchange="stub",
        client=Client(),
        fromdate=datetime(2024, 1, 1),
        todate=datetime(2024, 1, 1, 0, 2),
        timeframe=bt.TimeFrame.Minutes,
    )
    rows = run(d, runonce=False)
    assert [(r[0], r[4]) for r in rows] == [
        (datetime(2024, 1, 1, 0, 1), 20),
        (datetime(2024, 1, 1, 0, 2), 30),
    ]


def test_influx_query_and_projection(monkeypatch):
    import backtrader.feeds.influxfeed as module

    queries = []

    source = [
        {"open_p": 1, "high_p": 3, "low_p": 0.5, "close_p": 2, "volume": 3, "oi": 6},
        {"open_p": 2, "high_p": 5, "low_p": 1, "close_p": 4, "volume": 5, "oi": 9},
    ]

    class Result:
        def get_points(self):
            return iter(
                [
                    {
                        "time": "2024-01-01T00:00:00Z",
                        "open": source[0]["open_p"],
                        "high": max(row["high_p"] for row in source),
                        "low": min(row["low_p"] for row in source),
                        "close": source[-1]["close_p"],
                        "volume": sum(row["volume"] for row in source),
                        "openinterest": source[-1]["oi"],
                    }
                ]
            )

    class Stub:
        def __init__(self, *args):
            pass

        def query(self, q):
            queries.append(q)
            return Result()

    monkeypatch.setattr(module, "idbclient", Stub)
    rows = run(module.InfluxDB(dataname="X", compression=5, timeframe=bt.TimeFrame.Minutes))
    assert rows[0][1:] == (1, 5, 0.5, 4, 8, 9)
    for part in [
        'first("open_p")',
        'max("high_p")',
        'min("low_p")',
        'last("close_p")',
        'sum("volume")',
        'last("oi")',
        "fill(none)",
    ]:
        assert part in queries[0]


@pytest.mark.parametrize(
    "start,end",
    [
        (None, None),
        (datetime(2024, 1, 1), None),
        (None, datetime(2024, 2, 1)),
        (datetime(2024, 1, 1), datetime(2024, 2, 1)),
    ],
)
def test_yahoo_independent_dates(monkeypatch, start, end):
    import requests

    urls = []

    class Resp:
        status_code = 200
        text = 'CrumbStore {"crumb":"TOKEN"}'
        headers = {"Content-Type": "text/csv"}

    class Stub:
        def get(self, url, **kw):
            urls.append(url)
            return Resp()

    monkeypatch.setattr(requests, "Session", Stub)
    d = bt.feeds.YahooFinanceData(dataname="X", fromdate=start, todate=end, retries=0)
    d.start_v7()
    params = parse_qs(urlparse(urls[-1]).query)
    assert ("period1" in params) == (start is not None)
    assert ("period2" in params) == (end is not None)
    if end:
        assert int(params["period2"][0]) == int(
            datetime(2024, 2, 2, tzinfo=timezone.utc).timestamp()
        )


def test_renko_then_heikin_ashi_handles_removed_bar():
    d = bt.feeds.PandasData(
        dataname=frame(["2024-01-01", "2024-01-02", "2024-01-03"], [100, 100, 102])
    )
    d.addfilter(bt.filters.Renko, size=1)
    d.addfilter(bt.filters.HeikinAshi)
    rows = run(d, runonce=False)
    assert len(rows) == 1
    assert rows[0][0].day == 3


def test_crypto_bar_is_not_visible_to_faster_feed_midwindow():
    class Client:
        def get_trades(self, **kw):
            start = datetime(2024, 1, 1, tzinfo=timezone.utc)
            return pd.DataFrame(
                [
                    {
                        "trade_time": int(start.timestamp() * 1000) + s * 1000,
                        "trade_id": i,
                        "price": p,
                        "quantity": 1,
                    }
                    for i, (s, p) in enumerate([(0, 10), (40, 20), (60, 30)])
                ]
            )

    minute = bt.feeds.CryptoHFTData(
        dataname="X",
        exchange="stub",
        client=Client(),
        fromdate=datetime(2024, 1, 1),
        todate=datetime(2024, 1, 1, 0, 2),
        timeframe=bt.TimeFrame.Minutes,
    )
    faster = bt.feeds.PandasData(
        dataname=frame(["2024-01-01 00:00:10", "2024-01-01 00:01:10"], [1, 1]),
        timeframe=bt.TimeFrame.Seconds,
    )
    seen = []

    class Observer(bt.Strategy):
        def prenext(self):
            if len(self.data1):
                timestamp = self.data1.datetime.datetime()
                if len(self.data0):
                    timestamp = max(timestamp, self.data0.datetime.datetime())
                seen.append(
                    (
                        timestamp,
                        len(self.data0),
                        None if not len(self.data0) else self.data0.close[0],
                    )
                )

        def next(self):
            self.prenext()

    c = bt.Cerebro(stdstats=False)
    c.adddata(minute)
    c.adddata(faster)
    c.addstrategy(Observer)
    c.run(runonce=False)
    assert seen[0] == (datetime(2024, 1, 1, 0, 0, 10), 0, None)
    assert all(
        t < datetime(2024, 1, 1, 0, 0, 40) and n == 0 or t >= datetime(2024, 1, 1, 0, 0, 40)
        for t, n, _ in seen
    )


def test_crypto_compression_and_partial_query():
    class Client:
        def get_trades(self, **kw):
            start = datetime(2024, 1, 1, tzinfo=timezone.utc)
            return pd.DataFrame(
                [
                    {
                        "trade_time": int(start.timestamp() * 1000) + s * 1000,
                        "trade_id": i,
                        "price": p,
                        "quantity": 1,
                    }
                    for i, (s, p) in enumerate([(10, 1), (50, 2), (110, 3), (130, 4)])
                ]
            )

    d = bt.feeds.CryptoHFTData(
        dataname="X",
        exchange="stub",
        client=Client(),
        fromdate=datetime(2024, 1, 1, 0, 0, 20),
        todate=datetime(2024, 1, 1, 0, 2, 10),
        timeframe=bt.TimeFrame.Minutes,
        compression=2,
    )
    rows = run(d, runonce=False)
    assert [(r[0], r[1], r[4]) for r in rows] == [(datetime(2024, 1, 1, 0, 2), 2, 3)]


@pytest.mark.parametrize("preload", [True, False])
@pytest.mark.parametrize("tm", ["24:00:00", "23:60:00", "23:59:60"])
def test_csv_invalid_times_with_timezone(preload, tm):
    d = csvfeed(tm)
    d.p.tzinput = "UTC"
    with pytest.raises(ValueError):
        run(d, preload=preload, runonce=preload)


@pytest.mark.parametrize("preload", [False, True])
def test_calendar_stack_runs_downstream_once(preload):
    dates = ["2024-01-01", "2024-01-04"]
    data = bt.feeds.PandasData(dataname=frame(dates, [100, 104]))
    seen = []
    data.addfilter(bt.filters.CalendarDays)

    def adjust(d):
        seen.append((d.datetime.date().day, d.close[0]))
        d.close[0] += 1
        return False

    data.addfilter(adjust)
    rows = run(data, preload=preload, runonce=preload)
    assert seen == [(1, 100), (2, 101), (3, 101), (4, 104)]
    assert [(r[0].day, r[4]) for r in rows] == [(1, 101), (2, 102), (3, 102), (4, 105)]


@pytest.mark.parametrize("preload", [False, True])
def test_calendar_stack_downstream_drop_once(preload):
    data = bt.feeds.PandasData(dataname=frame(["2024-01-01", "2024-01-04"], [100, 104]))
    visited = []
    delivered = []
    data.addfilter(bt.filters.CalendarDays)

    def remove_second(d):
        visited.append(d.datetime.date().day)
        if d.datetime.date().day == 2:
            d.backwards()
            return True
        return False

    def observe(d):
        delivered.append(d.datetime.date().day)
        return False

    data.addfilter(remove_second)
    data.addfilter(observe)
    rows = run(data, preload=preload, runonce=preload)
    assert visited == [1, 2, 3, 4]
    assert delivered == [1, 3, 4]
    assert [r[0].day for r in rows] == [1, 3, 4]


@pytest.mark.parametrize("preload", [False, True])
def test_calendar_downstream_queues_and_resumes_next_filter(preload):
    from datetime import timedelta

    data = bt.feeds.PandasData(dataname=frame(["2024-01-01", "2024-01-04"], [100, 104]))
    visited = []
    data.addfilter(bt.filters.CalendarDays)

    def split_second(d):
        if d.datetime.date().day != 2:
            return False
        bar = [line[0] for line in d.itersize()]
        d.backwards()
        d._add2stack(bar)
        later = bar.copy()
        later[d.DateTime] = d.date2num(datetime(2024, 1, 2) + timedelta(hours=1))
        d._add2stack(later)
        return True

    def observe(d):
        visited.append(d.datetime.datetime())
        return False

    data.addfilter(split_second)
    data.addfilter(observe)
    rows = run(data, preload=preload, runonce=preload)
    expected = [
        datetime(2024, 1, 1),
        datetime(2024, 1, 2),
        datetime(2024, 1, 2, 1),
        datetime(2024, 1, 3),
        datetime(2024, 1, 4),
    ]
    assert visited == expected
    assert [r[0] for r in rows] == expected


@pytest.mark.parametrize("preload", [False, True])
def test_eof_last_queued_bars_follow_pipeline_and_deliver_fifo(preload):
    data = bt.feeds.PandasData(dataname=frame(["2024-01-01", "2024-01-04"], [100, 104]))
    seen = []
    data.addfilter(bt.filters.CalendarDays)

    class FinalBars:
        def __init__(self):
            self.done = False

        def __call__(self, d):
            return False

        def last(self, d):
            if self.done:
                return False
            self.done = True
            bar = [line[0] for line in d.itersize()]
            for day in (5, 6):
                output = bar.copy()
                output[d.DateTime] = d.date2num(datetime(2024, 1, day))
                output[d.Close] = day
                d._add2stack(output)
            return True

    data.addfilter(FinalBars())

    def observe(d):
        seen.append((d.datetime.date().day, d.close[0]))
        return False

    data.addfilter(observe)
    rows = run(data, preload=preload, runonce=preload)
    assert seen == [(1, 100), (2, 100), (3, 100), (4, 104), (5, 5), (6, 6)]
    assert [(r[0].day, r[4]) for r in rows] == seen


@pytest.mark.parametrize("preload", [False, True])
def test_calendar_with_splitter_stash_preserves_order_and_terminates(preload):
    values = frame(["2024-01-01", "2024-01-04"], [1, 4])
    values["high"] = [2, 5]
    values["low"] = [0.5, 3]
    values["close"] = [1.5, 4.5]
    values["volume"] = [2, 2]
    data = bt.feeds.PandasData(dataname=values)
    data.addfilter(bt.filters.CalendarDays, fill_vol=0, fill_oi=0)
    data.addfilter(bt.filters.DaySplitterClose)
    seen = []

    def observer(d):
        seen.append((d.datetime.datetime(), d.close[0]))
        if len(seen) > 12:
            raise AssertionError("filter stack/stash loop")
        return False

    data.addfilter(observer)
    rows = run(data, preload=preload, runonce=preload)
    assert len(rows) == len(seen) == 8
    assert [(r[0], r[4]) for r in rows] == seen
    assert [r[0].day for r in rows] == [1, 1, 2, 2, 3, 3, 4, 4]
    assert all(a[0] < b[0] for a, b in zip(rows, rows[1:]))


@pytest.mark.parametrize("preload", [False, True])
def test_eof_downstream_drop_keeps_next_queued_bar(preload):
    data = bt.feeds.PandasData(dataname=frame(["2024-01-01"], [10]))

    class LastTwo:
        def __init__(self):
            self.done = False

        def __call__(self, d):
            return False

        def last(self, d):
            if self.done:
                return False
            self.done = True
            bar = [line[0] for line in d.itersize()]
            for day in (2, 3):
                b = bar.copy()
                b[d.DateTime] = d.date2num(datetime(2024, 1, day))
                b[d.Close] = day
                d._add2stack(b)
            return True

    data.addfilter(LastTwo())
    visited = []

    def drop_day2(d):
        visited.append(d.datetime.date().day)
        if d.datetime.date().day == 2:
            d.backwards()
            return True
        return False

    data.addfilter(drop_day2)
    rows = run(data, preload=preload, runonce=preload)
    assert visited == [1, 2, 3]
    assert [row[0].day for row in rows] == [1, 3]


@pytest.mark.parametrize("preload", [False, True])
def test_eof_last_no_progress_does_not_loop_or_reproject(preload):
    data = bt.feeds.PandasData(dataname=frame(["2024-01-01"], [10]))
    calls = []

    class NoProgress:
        def __call__(self, d):
            return False

        def last(self, d):
            calls.append(1)
            if len(calls) > 3:
                raise AssertionError("no-progress EOF loop")
            return True

    data.addfilter(NoProgress())
    rows = run(data, preload=preload, runonce=preload)
    assert len(rows) == 1
    assert len(calls) == 1
