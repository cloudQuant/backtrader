import operator

import pandas as pd
import pytest

import backtrader as bt
from backtrader.lineroot import LineRoot
from backtrader.lineseries import LineSeries


def _feed(offset=0):
    frame = pd.DataFrame(
        {
            "open": [1.0 + offset, 3.0 + offset, 2.0 + offset],
            "high": [2.0 + offset, 3.0 + offset, 3.0 + offset],
            "low": [1.0 + offset, 1.0 + offset, 2.0 + offset],
            "close": [2.0 + offset, 1.0 + offset, 2.0 + offset],
            "volume": [5.0, 5.0, 5.0],
        },
        index=pd.date_range("2024-01-01", periods=3),
    )
    return bt.feeds.PandasData(dataname=frame)


class AliasIndicator(bt.Indicator):
    lines = ("result",)
    _mindatas = 2

    def __init__(self):
        assert self.data0_close is self.data0.close
        assert self.data1_close is self.data1.close
        assert self.data_close is self.data0.close
        assert self.data_0 is self.data0.lines[0]
        assert self.data1_0 is self.data1.lines[0]
        self.lines.result = self.data0.close + self.data1.close


@pytest.mark.parametrize("runonce", [False, True])
def test_aliases_and_comparisons_using_actual_strategy(runonce):
    observed = []

    class Strategy(bt.Strategy):
        def __init__(self):
            for i, data in enumerate(self.datas):
                assert getattr(self, f"data{i}") is data
                for j, name in enumerate(data.lines.getlinealiases()):
                    assert getattr(self, f"data{i}_{name}") is data.lines[j]
                    assert getattr(self, f"data{i}_{j}") is data.lines[j]
                    if i == 0:
                        assert getattr(self, f"data_{name}") is data.lines[j]
                        assert getattr(self, f"data_{j}") is data.lines[j]
            for name in ("data2", "data2_close", "data0_unknown", "data0_999", "data1_close_bad"):
                with pytest.raises(AttributeError):
                    getattr(self, name)
            self.expression = self.data0.close > self.data0.open
            assert isinstance(self.expression, LineRoot)  # stage 1 creates an expression
            self.ind = AliasIndicator(self.data0, self.data1)

        def next(self):
            c, o = self.data0.close[0], self.data0.open[0]
            assert self.data0_close[0] == c
            assert self.data1_close[0] == self.data1.close[0]
            comparisons = tuple(
                fn(self.data0.close, self.data0.open)
                for fn in (operator.lt, operator.le, operator.gt, operator.ge, operator.eq, operator.ne)
            )
            expected = tuple(fn(c, o) for fn in (operator.lt, operator.le, operator.gt, operator.ge, operator.eq, operator.ne))
            assert comparisons == expected
            assert self.data0.close > 0.5
            assert (self.data0.close > self.ind) == (c > self.ind[0])
            assert bool(self.expression[0]) == (c > o)
            observed.append(comparisons)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(_feed())
    cerebro.adddata(_feed(10))
    cerebro.addstrategy(Strategy)
    cerebro.run(runonce=runonce)
    assert len(observed) == 3
    assert observed == [
        (False, False, True, True, False, True),
        (True, True, False, False, False, True),
        (False, True, False, True, True, False),
    ]


@pytest.mark.parametrize("runonce", [False, True])
@pytest.mark.parametrize("when", ["init", "next"])
def test_missing_feed_fails_instead_of_creating_prices(runonce, when):
    class Strategy(bt.Strategy):
        def __init__(self):
            if when == "init":
                _ = self.data1

        def next(self):
            if when == "next":
                _ = self.data1[0]

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(_feed())
    cerebro.addstrategy(Strategy)
    with pytest.raises(AttributeError, match="data1"):
        cerebro.run(runonce=runonce)


def test_absent_feed_on_empty_lineseries_is_an_error():
    series = object.__new__(LineSeries)
    series.datas = []
    for name in ("data0", "data1", "data0_close", "data_close"):
        with pytest.raises(AttributeError):
            getattr(series, name)


@pytest.mark.parametrize("runonce", [False, True])
def test_numeric_secondary_input_is_a_constant_line(runonce):
    observed = []

    class CompareToNumber(bt.Indicator):
        lines = ("result",)
        _mindatas = 2

        def __init__(self):
            super().__init__()

        def next(self):
            self.lines.result[0] = self.data0[0] - self.data1[0]
            observed.append((self.data0[0], self.data1[0]))

    class Strategy(bt.Strategy):
        def __init__(self):
            self.ind = CompareToNumber(self.data.close, 3)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(_feed())
    cerebro.addstrategy(Strategy)
    cerebro.run(runonce=runonce)
    assert observed == [(2.0, 3.0), (1.0, 3.0), (2.0, 3.0)]
