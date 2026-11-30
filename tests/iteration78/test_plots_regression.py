"""Regressions for report and plotting truthfulness (iteration 78)."""

import gc
import weakref

import matplotlib

matplotlib.use("Agg")
import pandas as pd
import pytest
import backtrader as bt


def feed(prices, dates=None):
    dates = pd.date_range("2020-01-01", periods=len(prices)) if dates is None else dates
    frame = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), prices), index=dates)
    frame["volume"] = 1
    return bt.feeds.PandasData(dataname=frame)


def run(strategy=bt.Strategy, datas=None, **kwargs):
    c = bt.Cerebro(**kwargs)
    c.addstrategy(strategy)
    for i, data in enumerate(datas or [feed([100, 110, 120, 130, 140])]):
        c.adddata(data, name=f"feed{i}")
    return c.run()[0]


def test_equity_never_fabricates_buy_and_hold():
    from backtrader.reports.performance import PerformanceCalculator

    s = run(stdstats=False)
    dates, values = PerformanceCalculator(s).get_equity_curve()
    assert dates == values == []
    from backtrader.reports.reporter import ReportGenerator

    report = ReportGenerator(s)
    context = report._build_context()
    assert not context["equity_curve_available"]
    assert not context["equity_curve_img"]
    assert "Strategy equity history unavailable" in report._render_template(context)


@pytest.mark.parametrize("runonce", [False, True])
def test_equity_uses_strategy_not_sparse_feed_clock(runonce):
    from backtrader.reports.performance import PerformanceCalculator

    class Buy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(data=self.datas[1], size=1)

    dates = pd.to_datetime(["2020-01-01", "2020-01-03", "2020-01-05"])
    s = run(Buy, [feed([1, 3, 5], dates), feed([1, 2, 3, 4, 5])], runonce=runonce)
    times, values = PerformanceCalculator(s).get_equity_curve()
    assert [d.day for d in times] == [1, 2, 3, 4, 5]
    assert values == [10000, 10000, 10001, 10002, 10003]


def test_bokeh_slice_and_metadata():
    pytest.importorskip("bokeh")
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.tabs.metadata import MetadataTab

    class Buy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=1)

    s = run(Buy)
    _, page = BacktraderBokeh().create_figurepage(s, start=-3, preserveidx=True)
    assert list(page._data["index"]) == [2, 3, 4]
    assert list(page._data["equity"]) == [10010, 10020, 10030]
    m = MetadataTab._collect_metadata(s)
    assert (m["Start Date"], m["End Date"]) == ("2020-01-01", "2020-01-05")


def test_plotly_sparse_slice_and_markers():
    pytest.importorskip("plotly")
    from backtrader.plot.plot_plotly import PlotlyPlot

    class Buy(bt.Strategy):
        def __init__(self):
            self.sma = bt.ind.SMA(self.datas[1], period=2)

        def next(self):
            if len(self) == 2:
                self.buy(data=self.datas[1], size=1)

    dates = pd.to_datetime(["2020-01-01", "2020-01-03", "2020-01-05"])
    s = run(Buy, [feed([1, 3, 5], dates), feed([10, 20, 30, 40, 50])])
    fig = PlotlyPlot(volume=False).plot(s, start=2, end=5)[0]
    prices = {t.name: t for t in fig.data if t.name in ("feed0", "feed1")}
    assert list(prices["feed0"].y) == [3, 5]
    assert list(prices["feed1"].y) == [30, 40, 50]
    buys = [t for t in fig.data if t.name == "Buy"]
    assert len(buys) == 1 and buys[0].yaxis == prices["feed1"].yaxis
    sma = next(t for t in fig.data if "MovingAverageSimple" in t.name)
    assert list(sma.y) == [25, 35, 45]


def test_matplotlib_empty_feed_and_legend_does_not_leak():
    import matplotlib.pyplot as plt
    from matplotlib.legend import Legend
    from backtrader.plot.finance import plot_lineonclose

    old = len(Legend.get_default_handler_map())
    fig, ax = plt.subplots()
    plot_lineonclose(ax, [0, 1], [1, 2], label="price")
    ax.legend(handler_map=ax._bt_legend_handlers)
    ref = weakref.ref(fig)
    plt.close(fig)
    del ax, fig
    gc.collect()
    assert ref() is None
    assert len(Legend.get_default_handler_map()) == old
    early = feed([1, 2])
    late = feed([1, 2, 3, 4])
    s = run(datas=[early, late])
    from backtrader.plot import Plot

    figs = Plot(volume=False).plot(s, start=2, end=4, iplot=False)
    assert figs
    for f in figs:
        plt.close(f)


def test_live_bokeh_glyphs_receive_new_bar():
    pytest.importorskip("bokeh")
    from bokeh.document import Document
    from bokeh.models import Tabs
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.live.client import LiveClient

    class Live(bt.Strategy):
        client = None
        seen = None

        def next(self):
            if len(self) == 2:
                self.client = LiveClient(
                    Document(), BacktraderBokeh(use_default_tabs=False), self, 2
                )
                assert len(self.client.model.select_one({"type": Tabs}).tabs) > 0
            elif len(self) == 3:
                h = self.client._datahandler
                import time

                self.client.next()
                deadline = time.monotonic() + 3
                while h.get_last_idx() != 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert h.get_last_idx() == 2
                h._cb_push_adds()
                figure = self.client._figurepage.figures[0]
                source = figure.cds
                assert any(
                    r.data_source is source
                    for r in figure.figure.renderers
                    if hasattr(r, "data_source")
                )
                self.seen = list(source.data["close"])

        def stop(self):
            if self.client:
                self.client.stop()

    s = run(Live, [feed([10, 20, 30])])
    assert s.seen == [20, 30]


def test_live_filter_and_lookback_select_correct_feed():
    pytest.importorskip("bokeh")
    from bokeh.document import Document
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.live.client import LiveClient

    s = run(datas=[feed([1, 2, 3]), feed([10, 20, 30])])
    client = LiveClient(Document(), BacktraderBokeh(use_default_tabs=False), s, 2)
    try:
        assert list(client._figurepage.figures[0].cds.data["close"]) == [2, 3]
        client._filter = "Dfeed1"
        client.updatemodel()
        assert list(client._figurepage.figures[0].cds.data["close"]) == [20, 30]
    finally:
        client.stop()


def test_equity_from_timereturn_when_observer_not_enabled():
    from backtrader.reports.performance import PerformanceCalculator

    c = bt.Cerebro(stdstats=False)
    c.adddata(feed([100, 120, 150]))
    c.addstrategy(bt.Strategy)
    c.addanalyzer(bt.analyzers.TimeReturn, _name="timereturn")
    s = c.run()[0]
    dates, values = PerformanceCalculator(s).get_equity_curve()
    assert [d.day for d in dates] == [1, 2, 3]
    assert values == [10000, 10000, 10000]


def test_timereturn_unknown_basis_or_invalid_return_is_not_fabricated():
    from types import SimpleNamespace
    from backtrader.reports.performance import PerformanceCalculator

    class TimeReturn:
        def __init__(self, returns):
            self.returns = returns

        def get_analysis(self):
            return self.returns

    def strategy(cash, returns):
        return SimpleNamespace(
            observers=[], broker=SimpleNamespace(startingcash=cash), analyzers=[TimeReturn(returns)]
        )

    assert PerformanceCalculator(strategy(None, {1: 0.1})).get_equity_curve() == ([], [])
    assert PerformanceCalculator(strategy(100, {1: float("nan")})).get_equity_curve() == ([], [])


@pytest.mark.parametrize("style", ["line", "candle", "ohlc", "volume"])
def test_legend_handlers_are_local_and_figures_are_released(style):
    import matplotlib.pyplot as plt
    from matplotlib.legend import Legend
    from backtrader.plot.finance import plot_candlestick, plot_lineonclose, plot_ohlc, plot_volume

    original = len(Legend.get_default_handler_map())
    refs = []
    for _ in range(3):
        fig, ax = plt.subplots()
        if style == "line":
            plot_lineonclose(ax, [0, 1], [1, 2], label="series")
        elif style == "candle":
            plot_candlestick(ax, [0, 1], [1, 2], [2, 3], [0.5, 1], [1.5, 2.5], label="series")
        elif style == "ohlc":
            plot_ohlc(ax, [0, 1], [1, 2], [2, 3], [0.5, 1], [1.5, 2.5], label="series")
        else:
            plot_volume(ax, [0, 1], [1, 2], [1.5, 2.5], [10, 20], label="series")
        ax.legend(handler_map=ax._bt_legend_handlers)
        refs.append(weakref.ref(fig))
        plt.close(fig)
        del ax, fig
    gc.collect()
    assert all(ref() is None for ref in refs)
    assert len(Legend.get_default_handler_map()) == original


def test_bokeh_timereturn_intraday_is_causal_across_timezone_and_sparse_rows():
    pytest.importorskip("bokeh")
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from backtrader.bokeh.app import BacktraderBokeh

    class TimeReturn:
        def get_analysis(self):
            return {
                datetime(2020, 1, 1, 14, 30, tzinfo=timezone.utc): 0.1,
                datetime(2020, 1, 1, 15, 0, tzinfo=timezone.utc): 0.1,
            }

    app = BacktraderBokeh(use_default_tabs=False)
    s = SimpleNamespace(analyzers=[TimeReturn()], broker=SimpleNamespace(startingcash=100))
    times = pd.to_datetime(["2020-01-01 09:00", "2020-01-01 09:30", "2020-01-01 10:00"])
    frame = pd.DataFrame({"datetime": times})
    frame.attrs["bt_timezone"] = "America/New_York"
    values = [None] * len(frame)
    app._equity_from_timereturn(frame, s, values)
    assert values == pytest.approx([100, 110, 121])
    sparse = frame.iloc[[0, 2]].copy()
    values = [None, None]
    app._equity_from_timereturn(sparse, s, values)
    assert values == pytest.approx([100, 121])
    # Without a declared timezone, mixing local-naive and UTC-aware cannot be aligned.
    frame.attrs.clear()
    values = [None] * len(frame)
    app._equity_from_timereturn(frame, s, values)
    assert values == [None, None, None]


def test_bokeh_partial_cancel_fills_are_distinct_deduplicated_and_feed_bound():
    pytest.importorskip("bokeh")
    from datetime import datetime
    from types import SimpleNamespace
    from backtrader.bokeh.app import BacktraderBokeh

    s = run(datas=[feed([10, 20, 30, 40, 50]), feed([100, 200, 300, 400, 500])], stdstats=False)
    data = s.datas[0]
    bit1 = SimpleNamespace(dt=bt.date2num(datetime(2020, 1, 2)), size=1, price=19)
    bit2 = SimpleNamespace(dt=bt.date2num(datetime(2020, 1, 3)), size=1, price=29)
    bit3 = SimpleNamespace(dt=bit2.dt, size=1, price=31)
    bits = [bit1, bit2]

    def order(ref, p2, own=s, feed=data, executions=bits):
        return SimpleNamespace(
            ref=ref,
            owner=own,
            data=feed,
            status="Canceled",
            executed=SimpleNamespace(exbits=executions, p2=p2),
        )

    s._orders = [
        order(42, 1),
        order(42, 2),
        order(42, 2),
        order(43, 1, executions=[bit3]),
        order(44, 1, own=object(), executions=[bit3]),
        order(45, 1, feed=s.datas[1], executions=[bit3]),
    ]
    app = BacktraderBokeh(use_default_tabs=False)
    _, page = app.create_figurepage(s, start=1, end=3, preserveidx=True)
    fig = page.figures[0]
    assert list(fig.buy_cds.data["price"]) == [19, 29, 31]
    assert [t.day for t in fig.buy_cds.data["datetime"]] == [2, 3, 3]
    assert fig.sell_cds.data["price"] == []
    assert any(
        r.data_source is fig.buy_cds for r in fig.figure.renderers if hasattr(r, "data_source")
    )
    from bokeh.document import Document

    doc = Document()
    doc.add_root(fig.figure)
    assert doc.to_json()
    # A clone whose p2 stops before bit2 must not reveal the shared deque's future bit.
    s._orders = [order(42, 1)]
    _, page = app.create_figurepage(s, start=1, end=3, preserveidx=True)
    assert list(page.figures[0].buy_cds.data["price"]) == [19]
    # A window ending at Jan 2 cannot display later fills.
    s._orders = [order(42, 2)]
    _, page = app.create_figurepage(s, start=1, end=2, preserveidx=True)
    assert list(page.figures[0].buy_cds.data["price"]) == [19]


def test_bokeh_does_not_treat_daily_return_bucket_as_intraday_release():
    pytest.importorskip("bokeh")
    from datetime import datetime
    from types import SimpleNamespace
    from backtrader.bokeh.app import BacktraderBokeh

    class TimeReturn:
        timeframe = bt.TimeFrame.Days

        def get_analysis(self):
            return {datetime(2020, 1, 1): 0.1}

    strategy = SimpleNamespace(analyzers=[TimeReturn()], broker=SimpleNamespace(startingcash=100))
    frame = pd.DataFrame({"datetime": pd.to_datetime(["2020-01-01 09:00", "2020-01-01 15:00"])})
    frame.attrs["bt_timeframe"] = bt.TimeFrame.Minutes
    values = [None, None]
    BacktraderBokeh()._equity_from_timereturn(frame, strategy, values)
    assert values == [None, None]


def test_live_bokeh_same_bar_fill_patch_updates_marker_source():
    pytest.importorskip("bokeh")
    from datetime import datetime
    from types import SimpleNamespace
    from bokeh.document import Document
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.live.client import LiveClient

    s = run(datas=[feed([10, 20, 30])], stdstats=False)
    client = LiveClient(Document(), BacktraderBokeh(use_default_tabs=False), s, 2)
    try:
        fig = client._figurepage.figures[0]
        assert not fig.buy_cds.data["price"]
        bit = SimpleNamespace(dt=bt.date2num(datetime(2020, 1, 3)), size=1, price=29.5)
        order = SimpleNamespace(
            ref=42,
            owner=s,
            data=s.datas[0],
            executed=SimpleNamespace(exbits=[bit], p2=1),
            status="Canceled",
        )
        s._orders = [order, order]
        handler = client._datahandler
        rows = client._app.generate_data(figid=client._figid, start=1, preserveidx=True)
        handler._process(rows)
        handler._cb_push_patches()
        assert list(fig.buy_cds.data["price"]) == [29.5]
        assert len(fig.buy_cds.data["datetime"]) == 1
    finally:
        client.stop()


def test_bokeh_candle_widths_respect_periods_and_ignore_session_gaps():
    pytest.importorskip("bokeh")
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.plot_adapter import BokehPlot

    app = BacktraderBokeh(candle_fallback_width_ms=120000, candle_max_inferred_gap_ms=3600000)
    frame = pd.DataFrame(
        {
            "datetime": pd.to_datetime(
                ["2020-01-03 14:59", "2020-01-03 15:00", "2020-01-06 09:00", "2020-01-06 09:01"]
            )
        }
    )
    frame.attrs.update(bt_timeframe=bt.TimeFrame.Minutes, bt_compression=5)
    assert app._candle_widths(frame) == [210000] * 4
    frame.attrs.update(bt_timeframe=bt.TimeFrame.Days, bt_compression=1)
    assert app._candle_widths(frame) == pytest.approx([60480000] * 4)
    frame.attrs.update(bt_timeframe=bt.TimeFrame.Ticks, bt_compression=1)
    assert app._candle_widths(frame) == [120000, 120000, 120000, 42000]
    single = frame.iloc[:1].copy()
    assert app._candle_widths(single) == [120000]
    sparse_only = frame.iloc[[0, 2]].copy()
    assert app._candle_widths(sparse_only) == [120000, 120000]
    isolated_gap = pd.DataFrame(
        {"datetime": pd.to_datetime(["2020-01-03 09:00", "2020-01-03 09:50"])}
    )
    assert app._candle_widths(isolated_gap) == [120000, 120000]
    shorter = pd.DataFrame(
        {
            "datetime": pd.to_datetime(
                ["2020-01-03 09:00", "2020-01-03 09:05", "2020-01-03 09:10", "2020-01-03 09:11"]
            )
        }
    )
    assert app._candle_widths(shorter) == [120000, 120000, 210000, 42000]
    assert BokehPlot(candle_fallback_width_ms=1234)._app.p.candle_fallback_width_ms == 1234
    with pytest.raises(ValueError):
        BacktraderBokeh(candle_fallback_width_ms=0)


def test_live_bokeh_candle_scheme_colors_update_for_new_bar():
    pytest.importorskip("bokeh")
    from bokeh.document import Document
    from backtrader.bokeh.app import BacktraderBokeh
    from backtrader.bokeh.live.client import LiveClient
    from backtrader.bokeh.schemes import Tradimo

    scheme = Tradimo()
    scheme.barup = "#111111"
    scheme.bardown = "#222222"
    scheme.barup_wick = "#333333"
    scheme.bardown_wick = "#444444"
    scheme.barup_outline = "#555555"
    scheme.bardown_outline = "#666666"

    class LiveCandles(bt.Strategy):
        client = None
        values = None

        def next(self):
            if len(self) == 2:
                app = BacktraderBokeh(style="candle", scheme=scheme, use_default_tabs=False)
                self.client = LiveClient(Document(), app, self, 2)
            elif len(self) == 3:
                import time

                handler = self.client._datahandler
                self.client.next()
                deadline = time.monotonic() + 3
                while handler.get_last_idx() != 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert handler.get_last_idx() == 2
                handler._cb_push_adds()
                fig = self.client._figurepage.figures[0]
                source = fig.cds
                renderers = {
                    type(r.glyph).__name__: r for r in fig.figure.renderers if hasattr(r, "glyph")
                }
                assert renderers["Segment"].data_source is source
                assert renderers["VBar"].data_source is source
                assert renderers["Segment"].glyph.line_color == "candle_wick_color"
                assert renderers["VBar"].glyph.line_color == "candle_outline_color"
                assert renderers["VBar"].glyph.fill_color == "candle_color"
                self.values = {
                    key: list(source.data[key])
                    for key in (
                        "candle_color",
                        "candle_wick_color",
                        "candle_outline_color",
                        "candle_width",
                    )
                }

        def stop(self):
            if self.client:
                self.client.stop()

    idx = pd.date_range("2020-01-01 09:00", periods=3, freq="min")
    frame = pd.DataFrame(
        {
            "open": [10, 10, 10],
            "high": [12, 12, 13],
            "low": [8, 8, 8],
            "close": [11, 9, 12],
            "volume": [1, 1, 1],
        },
        index=idx,
    )
    data = bt.feeds.PandasData(dataname=frame, timeframe=bt.TimeFrame.Minutes, compression=1)
    s = run(LiveCandles, [data], stdstats=False)
    assert s.values == {
        "candle_color": ["#222222", "#111111"],
        "candle_wick_color": ["#444444", "#333333"],
        "candle_outline_color": ["#666666", "#555555"],
        "candle_width": [42000, 42000],
    }


@pytest.mark.parametrize("unknown", [False, True])
def test_reports_and_bokeh_consume_real_trade_analyzer_economics(unknown, tmp_path):
    import json
    from types import SimpleNamespace
    from bokeh.document import Document
    from bokeh.models import ColumnDataSource
    from backtrader.analyzers.tradeanalyzer import TradeAnalyzer
    from backtrader.bokeh.app import BacktraderBokeh, FigurePage
    from backtrader.bokeh.tabs.performance import PerformanceTab
    from backtrader.reports.performance import PerformanceCalculator
    from backtrader.reports.reporter import ReportGenerator

    s = run(datas=[feed([10, 20, 30])], stdstats=False)
    analyzer = TradeAnalyzer()
    analyzer.notify_trade(SimpleNamespace(justopened=True))
    fields = {
        "justopened": False,
        "status": 2,
        "Closed": 2,
        "ref": 1,
        "long": True,
        "barlen": 2,
        "pnl": 6.0,
        "pnlcomm": 5.0,
    }
    if unknown:
        fields.update(
            pnl=None,
            pnlcomm=None,
            economic_status={"version": 1, "commission_available": False, "pnl_available": False},
        )
    analyzer.notify_trade(SimpleNamespace(**fields))
    analyzer.notify_trade(SimpleNamespace(justopened=True))
    analyzer.stop()
    s.analyzers.append(analyzer, name="tradeanalyzer")
    calc = PerformanceCalculator(s)
    metrics = calc.get_all_metrics()
    assert (metrics["total_number_trades"], metrics["trades_open"], metrics["trades_closed"]) == (
        2,
        1,
        1,
    )
    assert metrics["trades_won"] == (None if unknown else 1)
    assert metrics["rpl"] == (None if unknown else 5.0)
    assert metrics["pct_winning"] == (None if unknown else 100.0)

    generator = ReportGenerator(s)
    html_path = tmp_path / "report.html"
    json_path = tmp_path / "report.json"
    generator.generate_html(str(html_path))
    generator.generate_json(str(json_path))
    html = html_path.read_text(encoding="utf-8")
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["metrics"]["trades"]["total"] == 2
    assert report["metrics"]["trades"]["open"] == 1
    assert report["metrics"]["trades"]["closed"] == 1
    assert report["metrics"]["trades"]["won"] == (None if unknown else 1)
    assert report["metrics"]["pnl"]["net_profit"] == (None if unknown else 5.0)
    assert "Open Trades" in html
    if unknown:
        assert "Unavailable" in html and "N/A" in html
        assert report["metrics"]["trades"]["pnl_status"] == "PNL_INCOMPLETE"

    app = BacktraderBokeh(use_default_tabs=False)
    tab = PerformanceTab(app, FigurePage(s))
    bokeh_metrics = tab._collect_metrics(s)
    assert (
        bokeh_metrics["total_trades"],
        bokeh_metrics["total_open"],
        bokeh_metrics["total_closed"],
    ) == (2, 1, 1)
    assert bokeh_metrics["won_trades"] == (None if unknown else 1)
    assert bokeh_metrics["net_pnl"] == (None if unknown else 5.0)
    table = tab._get_trade_metrics(bokeh_metrics)
    returns = tab._get_returns_metrics(bokeh_metrics)
    assert table["Winning Trades"] == ("N/A" if unknown else "1")
    assert table["Win Rate"] == ("N/A" if unknown else "100.0%")
    assert returns["Net P&L"] == ("N/A" if unknown else "$5.00")
    panel = tab.get_panel()
    doc = Document()
    doc.add_root(panel.child)
    assert doc.to_json()
    tables = list(panel.child.select({"type": ColumnDataSource}))
    assert any("Total Trades" in source.data.get("metric", []) for source in tables)
