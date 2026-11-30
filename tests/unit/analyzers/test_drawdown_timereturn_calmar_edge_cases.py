"""Edge case tests for drawdown, timereturn, calmar zero-value fixes (Round 20).

Tests:
- DrawDown: zero peak value should not cause ZeroDivisionError
- TimeReturn: zero start value should not cause ZeroDivisionError
- Calmar: zero/negative values should not cause ZeroDivisionError/ValueError
"""
import math
from unittest.mock import MagicMock, patch, PropertyMock

import pytest


class TestDrawdownZeroPeak:
    """Test DrawDown analyzer with zero peak value."""

    def _make_analyzer(self):
        from backtrader.analyzers.drawdown import TimeDrawDown
        analyzer = TimeDrawDown.__new__(TimeDrawDown)
        analyzer.dd = 0.0
        analyzer.maxdd = 0.0
        analyzer.maxddlen = 0
        analyzer.peak = 0.0
        analyzer.ddlen = 0
        analyzer._fundmode = False
        analyzer.strategy = MagicMock()
        return analyzer

    def test_zero_peak_no_crash(self):
        """peak=0 should produce dd=0, not ZeroDivisionError."""
        analyzer = self._make_analyzer()
        analyzer.peak = 0.0
        analyzer.strategy.broker.getvalue.return_value = 0.0
        analyzer.on_dt_over()
        assert analyzer.dd == 0.0

    def test_zero_peak_positive_value(self):
        """peak=0 but value > 0 should update peak, dd=0."""
        analyzer = self._make_analyzer()
        analyzer.peak = 0.0
        analyzer.strategy.broker.getvalue.return_value = 100.0
        analyzer.on_dt_over()
        # value > peak → peak updated to 100
        assert analyzer.peak == 100.0
        assert analyzer.dd == 0.0

    def test_normal_drawdown(self):
        """Normal drawdown calculation should work correctly."""
        analyzer = self._make_analyzer()
        analyzer.peak = 100.0
        analyzer.strategy.broker.getvalue.return_value = 90.0
        analyzer.on_dt_over()
        assert analyzer.dd == pytest.approx(10.0)

    def test_no_drawdown(self):
        """No drawdown when value equals peak."""
        analyzer = self._make_analyzer()
        analyzer.peak = 100.0
        analyzer.strategy.broker.getvalue.return_value = 100.0
        analyzer.on_dt_over()
        assert analyzer.dd == pytest.approx(0.0)

    @pytest.mark.parametrize("value", ["bad", complex(1.0, 1.0), float("nan")])
    def test_invalid_value_degrades_to_zero(self, value):
        """Test that invalid broker values (string, complex, nan) degrade to zero drawdown."""
        analyzer = self._make_analyzer()
        analyzer.peak = 100.0
        analyzer.strategy.broker.getvalue.return_value = value
        analyzer.on_dt_over()
        assert analyzer.dd == 0.0
        assert analyzer.maxdd == 0.0


class TestDrawDownInvalidValue:
    """Test DrawDown analyzer with invalid notify values."""

    def _make_analyzer(self):
        from backtrader.analyzers.drawdown import DrawDown

        analyzer = DrawDown.__new__(DrawDown)
        analyzer.create_analysis()
        analyzer._fundmode = False
        return analyzer

    @pytest.mark.parametrize("value", ["bad", complex(1.0, 1.0), float("nan")])
    def test_invalid_notify_value_degrades_to_zero(self, value):
        """Test that invalid fund values (string, complex, nan) degrade to zero drawdown."""
        analyzer = self._make_analyzer()
        analyzer.notify_fund(cash=0.0, value=value, fundvalue=0.0, shares=0.0)
        analyzer.next()
        assert analyzer.rets.moneydown == 0.0
        assert analyzer.rets.drawdown == 0.0
        assert analyzer.rets.max.moneydown == 0.0
        assert analyzer.rets.max.drawdown == 0.0


class TestTimeReturnZeroStart:
    """Test TimeReturn analyzer with zero start value."""

    def _make_analyzer(self):
        from backtrader.analyzers.timereturn import TimeReturn
        analyzer = TimeReturn.__new__(TimeReturn)
        analyzer.rets = {}
        analyzer.dtkey = "2021-01-01"
        analyzer._lastvalue = None
        return analyzer

    def test_zero_start_value(self):
        """_value_start=0 should return 0.0, not ZeroDivisionError."""
        analyzer = self._make_analyzer()
        analyzer._value = 100.0
        analyzer._value_start = 0.0
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == 0.0

    def test_normal_return(self):
        """Normal return calculation should work."""
        analyzer = self._make_analyzer()
        analyzer._value = 110.0
        analyzer._value_start = 100.0
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == pytest.approx(0.1)

    def test_negative_return(self):
        """Negative return should work."""
        analyzer = self._make_analyzer()
        analyzer._value = 90.0
        analyzer._value_start = 100.0
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == pytest.approx(-0.1)

    def test_nan_return_degrades_to_zero(self):
        """NaN returns should degrade to 0.0 rather than leaking non-finite values."""
        analyzer = self._make_analyzer()
        analyzer._value = float("nan")
        analyzer._value_start = 100.0
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == 0.0

    @pytest.mark.parametrize("value", ["bad", complex(1.0, 1.0)])
    def test_invalid_value_degrades_to_zero(self, value):
        """Test that invalid current value (string, complex) degrades to zero return."""
        analyzer = self._make_analyzer()
        analyzer._value = value
        analyzer._value_start = 100.0
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == 0.0

    @pytest.mark.parametrize("value_start", ["bad", complex(1.0, 1.0)])
    def test_invalid_start_value_degrades_to_zero(self, value_start):
        """Test that invalid start value (string, complex) degrades to zero return."""
        analyzer = self._make_analyzer()
        analyzer._value = 100.0
        analyzer._value_start = value_start
        with patch.object(type(analyzer).__mro__[1], "next", return_value=None):
            analyzer.next()
        assert analyzer.rets["2021-01-01"] == 0.0


class TestCalmarZeroValue:
    """Calmar is undefined for invalid or drawdown-free rolling windows."""

    def _make_analyzer(self, start_value, end_value):
        import collections
        from types import SimpleNamespace
        from backtrader.analyzers.calmar import Calmar
        analyzer = Calmar.__new__(Calmar)
        analyzer.p = SimpleNamespace(period=1)
        analyzer._values = collections.deque([start_value], maxlen=2)
        analyzer._annual_periods = 12.0
        analyzer._current_key = "2021-01-01"
        analyzer._current_value = end_value
        analyzer.strategy = SimpleNamespace()
        analyzer.rets = {}
        return analyzer

    @pytest.mark.parametrize("start,end", [(0., 100.), (100., -50.), (100., float("nan")),
        ("bad",110.), (complex(1.,1.),110.), (100.,"bad"), (100.,complex(1.,1.)), (100.,110.)])
    def test_invalid_or_no_drawdown_is_nan(self, start, end):
        analyzer = self._make_analyzer(start, end)
        analyzer._finish_period()
        assert math.isnan(analyzer.calmar)

    def test_normal_calmar(self):
        analyzer = self._make_analyzer(100., 90.)
        analyzer._finish_period()
        assert analyzer.calmar == pytest.approx(((.9 ** 12) - 1) / .1)


class TestReturnsNonFiniteRatio:
    """Test Returns analyzer handling of zero/non-finite compound ratios."""

    def _make_analyzer(self, end_value, start_value=100.0):
        from backtrader.analyzers.returns import Returns

        analyzer = Returns.__new__(Returns)
        analyzer._fundmode = False
        analyzer._value_start = start_value
        analyzer._value_end = None
        analyzer._tcount = 1
        analyzer.rets = {}
        analyzer.p = MagicMock(tann=1.0)
        analyzer.strategy = MagicMock()
        analyzer.strategy.broker.getvalue.return_value = end_value
        return analyzer

    def test_zero_end_value_produces_negative_infinity(self):
        """Test that zero end value produces negative infinity for all return metrics."""
        analyzer = self._make_analyzer(0.0)

        with patch.object(type(analyzer).__mro__[1], "stop", return_value=None):
            analyzer.stop()

        assert analyzer.rets["rtot"] == float("-inf")
        assert analyzer.rets["ravg"] == float("-inf")
        assert analyzer.rets["rnorm"] == float("-inf")

    def test_nan_end_value_produces_negative_infinity(self):
        """Test that nan end value produces negative infinity for all return metrics."""
        analyzer = self._make_analyzer(float("nan"))

        with patch.object(type(analyzer).__mro__[1], "stop", return_value=None):
            analyzer.stop()

        assert analyzer.rets["rtot"] == float("-inf")
        assert analyzer.rets["ravg"] == float("-inf")
        assert analyzer.rets["rnorm"] == float("-inf")

    @pytest.mark.parametrize(
        "start_value,end_value",
        [
            (100.0, "bad"),
            (100.0, complex(1.0, 1.0)),
            ("bad", 110.0),
            (complex(1.0, 1.0), 110.0),
        ],
    )
    def test_invalid_account_values_produce_negative_infinity(self, start_value, end_value):
        """Test that invalid account values (string, complex) produce negative infinity."""
        analyzer = self._make_analyzer(end_value=end_value, start_value=start_value)

        with patch.object(type(analyzer).__mro__[1], "stop", return_value=None):
            analyzer.stop()

        assert analyzer.rets["rtot"] == float("-inf")
        assert analyzer.rets["ravg"] == float("-inf")
        assert analyzer.rets["rnorm"] == float("-inf")


class TestVwrNonFiniteInputs:
    """Test VWR analyzer handling of non-finite period inputs."""

    def test_nan_period_value_degrades_to_zero(self):
        """Test that nan period value degrades VWR to zero."""
        from backtrader.analyzers.vwr import VWR

        analyzer = VWR.__new__(VWR)
        analyzer._pis = [100.0]
        analyzer._pns = [float("nan")]
        analyzer._returns = MagicMock()
        analyzer._returns.get_analysis.return_value = {"ravg": 0.1, "rnorm100": 5.0}
        analyzer.p = MagicMock(sdev_max=2.0, tau=0.2)
        analyzer.rets = {}

        with patch.object(type(analyzer).__mro__[1], "stop", return_value=None):
            analyzer.stop()

        assert analyzer.rets["vwr"] == 0.0

    @pytest.mark.parametrize(
        "start_value,end_value",
        [
            (100.0, "bad"),
            (100.0, complex(1.0, 1.0)),
            ("bad", 110.0),
            (complex(1.0, 1.0), 110.0),
        ],
    )
    def test_invalid_period_values_degrade_to_zero(self, start_value, end_value):
        """Test that invalid period values (string, complex) degrade VWR to zero."""
        from backtrader.analyzers.vwr import VWR

        analyzer = VWR.__new__(VWR)
        analyzer._pis = [start_value]
        analyzer._pns = [end_value]
        analyzer._returns = MagicMock()
        analyzer._returns.get_analysis.return_value = {"ravg": 0.1, "rnorm100": 5.0}
        analyzer.p = MagicMock(sdev_max=2.0, tau=0.2)
        analyzer.rets = {}

        with patch.object(type(analyzer).__mro__[1], "stop", return_value=None):
            analyzer.stop()

        assert analyzer.rets["vwr"] == 0.0
