"""All-scalar research operators use their real owner's clock."""

import math

import backtrader as bt
import pytest

from backtrader.research.operators import (
    Add,
    Divide,
    EqualTo,
    Log,
    LogicalAnd,
    OperatorInputError,
    OperatorReason,
    Power,
    SignedPower,
    Sqrt,
    Where,
)
from tests.unit.test_factor_research_operators import _frame, _run


@pytest.mark.parametrize("runonce", [False, True])
def test_all_scalar_operators_use_owner_clock_and_preserve_reason(runonce):
    class Probe(bt.Strategy):
        def __init__(self):
            self.nodes = (
                Add(2.0, 3.0),
                Divide(1.0, 0.0),
                Power(0.0, 0.0),
                SignedPower(0.0, -1.0),
                Sqrt(9.0),
                Log(-1.0),
                EqualTo(1.0, 1.0),
                LogicalAnd(1.0, 0.0),
                Where(1.0, 7.0, 8.0),
            )
            self.output = []

        def next(self):
            self.output.append([(node.value[0], int(node.reason[0])) for node in self.nodes])

    result = _run(Probe, [("asset", _frame([10.0, 11.0, 12.0]))], runonce=runonce)
    assert len(result.output) == 3
    for row in result.output:
        assert row[0] == (5.0, OperatorReason.READY)
        assert math.isnan(row[1][0]) and row[1][1] == OperatorReason.DOMAIN_ERROR
        assert row[2] == (1.0, OperatorReason.READY)
        assert math.isnan(row[3][0]) and row[3][1] == OperatorReason.DOMAIN_ERROR
        assert row[4] == (3.0, OperatorReason.READY)
        assert math.isnan(row[5][0]) and row[5][1] == OperatorReason.DOMAIN_ERROR
        assert row[6] == (1.0, OperatorReason.READY)
        assert row[7] == (0.0, OperatorReason.READY)
        assert row[8] == (7.0, OperatorReason.READY)


def test_scalar_operator_without_owner_rejects_scheduling():
    node = Add(2.0, 3.0)
    with pytest.raises(OperatorInputError, match="owner data clock"):
        node._once()


@pytest.mark.parametrize("runonce", [False, True])
def test_scalar_child_uses_indicator_secondary_feed_clock(runonce):
    class Secondary(bt.Indicator):
        lines = ("output",)

        def __init__(self):
            self.constant = Add(4.0, 5.0)

        def next(self):
            self.lines.output[0] = self.constant.value[0]

    class Probe(bt.Strategy):
        def __init__(self):
            self.secondary = Secondary(self.datas[1])

    result = _run(
        Probe,
        [("primary", _frame([1.0, 2.0, 3.0])), ("secondary", _frame([10.0, 11.0]))],
        runonce=runonce,
    )
    assert result.secondary.constant._clock is result.datas[1]
    assert list(result.secondary.constant.value.array)[:2] == [9.0, 9.0]
