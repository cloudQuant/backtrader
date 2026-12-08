#!/usr/bin/env python
"""Permanent regression contract for R71-095 LineBuffer negative-index underflow protection."""

from __future__ import annotations

import math
import pandas as pd
import pytest

import backtrader as bt


def _make_distinct_df() -> pd.DataFrame:
    # Make tail values huge (9000+) so any illegal negative-index wraparound is unmistakable
    idx = pd.to_datetime([f"2024-01-{d:02d}" for d in range(1, 11)])
    closes = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 9100.0, 9200.0, 9300.0]
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [100.0] * 10,
            "openinterest": [0.0] * 10,
        },
        index=idx,
    )


@pytest.mark.parametrize("preload", [True, False])
@pytest.mark.parametrize("runonce", [True, False])
def test_data_feed_line_negative_underflow_raises_indexerror_while_indicator_returns_nan(
    preload: bool, runonce: bool
) -> None:
    if not preload and runonce:
        pytest.skip("backtrader disables runonce when preload=False")

    observed_data_errors: list[bool] = []
    observed_ind_nans: list[bool] = []

    class ProbeInd(bt.Indicator):
        lines = ("val",)

        def __init__(self):
            self.addminperiod(1)

        def next(self):
            self.lines.val[0] = self.data.close[0] * 2.0

    class S(bt.Strategy):
        def __init__(self):
            self.ind = ProbeInd(self.data)

        def next(self):
            if len(self.data) == 1:
                with pytest.raises(IndexError):
                    _ = self.data.close[-1]
                with pytest.raises(IndexError):
                    _ = self.data.datetime[-2]
                observed_data_errors.append(True)

                underflow_ind_val = self.ind.val[-1]
                assert isinstance(underflow_ind_val, float) and math.isnan(underflow_ind_val)
                observed_ind_nans.append(True)

    c = bt.Cerebro(preload=preload, runonce=runonce)
    c.adddata(bt.feeds.PandasData(dataname=_make_distinct_df()))
    c.addstrategy(S)
    c.run()

    assert observed_data_errors == [True]
    assert observed_ind_nans == [True]


def test_fault_injection_self_check_detects_missing_data_feed_line_guard() -> None:
    """Self-test proving this contract suite fails if _is_data_feed_line protection is removed."""
    fault_detected = False

    class FaultProbeStrat(bt.Strategy):
        def next(self):
            nonlocal fault_detected
            if len(self.data) == 1:
                orig_flag = getattr(self.data.close, "_is_data_feed_line", False)
                assert orig_flag is True
                try:
                    self.data.close._is_data_feed_line = False
                    # Without _is_data_feed_line=True, reading [-1] at bar 1 does NOT raise IndexError
                    leaked = self.data.close[-1]
                    fault_detected = not isinstance(leaked, Exception)
                finally:
                    self.data.close._is_data_feed_line = orig_flag

    c = bt.Cerebro(preload=True, runonce=True)
    c.adddata(bt.feeds.PandasData(dataname=_make_distinct_df()))
    c.addstrategy(FaultProbeStrat)
    c.run()
    assert fault_detected is True
