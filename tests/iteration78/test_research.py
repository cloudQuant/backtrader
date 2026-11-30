"""Regression tests for iteration 78 research input contracts."""

import datetime as dt
import runpy

import numpy as np
import pandas as pd
import pytest

from backtrader.errors import DatasetError, ResearchConfigError
from backtrader.research import FactorPanel, write_factor_report
from backtrader.research.alpha101 import Alpha028Native
from backtrader.research.live_cohort import LiveCohortFrozenError
from backtrader.research.specs import FactorSpec


def _panel():
    dates = pd.date_range("2024-01-01", periods=4, tz="UTC", name="close_time")
    grid = pd.DataFrame({"open_time": dates}, index=dates)
    ix = pd.MultiIndex.from_product([dates, ["A", "B"]], names=["time", "asset"])
    factors = pd.DataFrame({"alpha": [1.0, 99.0, 2.0, 98.0, 3.0, 97.0, 4.0, 96.0]}, index=ix)
    prices = pd.DataFrame(
        {"A": [10.0, 11.0, 12.0, 13.0], "B": [20.0, 21.0, 22.0, 23.0]}, index=dates
    )
    pool = pd.DataFrame(
        {"A": [True, True, False, False], "B": [False, False, True, True]}, index=dates
    )
    return FactorPanel(
        factors=factors,
        grid=grid,
        prices_open=prices,
        prices_close=prices,
        universe=pool,
        directions={"alpha": 1},
    )


def _read(panel, path):
    return FactorPanel.from_csv(
        path,
        start=panel.start,
        end=panel.end,
        directions=panel.directions,
        target_order=panel.target_order,
        factor_order=panel.factor_order,
    )


def test_pool_csv_roundtrip_preserves_false(tmp_path):
    panel = _panel()
    panel.to_csv(tmp_path / "panel")
    pd.testing.assert_frame_equal(_read(panel, tmp_path / "panel").universe, panel.universe)


@pytest.mark.parametrize("corruption", ["missing", "empty", "invalid", "duplicate"])
def test_pool_csv_rejects_missing_empty_invalid_and_duplicate(tmp_path, corruption):
    panel = _panel()
    path = tmp_path / "panel"
    panel.to_csv(path)
    csv = path / "universe.csv"
    frame = pd.read_csv(csv, dtype=str)
    if corruption == "missing":
        frame = frame.iloc[1:]
    elif corruption == "empty":
        frame.loc[0, "universe"] = ""
    elif corruption == "invalid":
        frame.loc[0, "universe"] = "unexpected"
    else:
        frame = pd.concat([frame, frame.iloc[[0]]], ignore_index=True)
    frame.to_csv(csv, index=False)
    with pytest.raises(DatasetError):
        _read(panel, path)


def test_report_masks_only_factor_values_and_retains_forward_prices(monkeypatch, tmp_path):
    import fincore.report.factor as target

    seen = {}

    def capture(factor, prices, path, **kwargs):
        seen.update(factor=factor, prices=prices, kwargs=kwargs)
        return path

    monkeypatch.setattr(target, "write_factor_report", capture)
    panel = _panel()
    write_factor_report(panel, "alpha", tmp_path / "report.html")
    assert seen["factor"].tolist()[:4:2] == [1.0, 2.0]
    assert np.isnan(seen["factor"].tolist()[1:4:2]).all()
    assert np.isnan(seen["factor"].tolist()[4:8:2]).all()
    assert seen["factor"].tolist()[5:8:2] == [97.0, 96.0]
    assert seen["prices"] is panel.prices_open
    assert seen["prices"].loc[panel.prices_open.index[-1], "A"] == 13.0
    assert seen["kwargs"]["next_open"]


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("offset", [-1, 6])
def test_same_role_availability_conflict_freezes(published, offset):
    helpers = runpy.run_path("tests/unit/test_live_bar_cohort.py")
    cohort, feeds = helpers["make_cohort"](member_count=1, count=1)
    feed = feeds["asset-0"]
    event = helpers["make_event"]("asset-0", 0)
    assert not cohort.capture_bar(feed, event, source_role="live").duplicate
    assert cohort.capture_bar(feed, dict(event), source_role="live").duplicate
    if published:
        helpers["deliver_prepared"](cohort, feeds, 20_000)
    changed = dict(event)
    changed["available_at"] += dt.timedelta(seconds=offset)
    with pytest.raises(LiveCohortFrozenError):
        cohort.capture_bar(feed, changed, source_role="live")
    assert cohort.frozen


def test_history_live_overlap_permits_distinct_availability():
    helpers = runpy.run_path("tests/unit/test_live_bar_cohort.py")
    cohort, feeds = helpers["make_cohort"](member_count=1, count=1)
    feed = feeds["asset-0"]
    history = helpers["make_event"]("asset-0", 0, source_role="history")
    live = dict(
        history,
        bar_id="live",
        connection_generation="gen-live",
        bar_sequence=50,
        available_at=history["available_at"] + dt.timedelta(seconds=3),
    )
    cohort.capture_bar(feed, history, source_role="history")
    assert cohort.capture_bar(feed, live, source_role="live").duplicate


def test_direct_adv_does_not_need_or_use_dollar_volume():
    bindings = {name: "feed:target:" + name for name in ("low", "high", "close", "adv20")}
    spec = FactorSpec(
        name="alpha28", indicator=Alpha028Native, panel_line="factor", field_bindings=bindings
    )
    from backtrader.research._field_dependencies import active_formula_fields
    from backtrader.strategies.factor_strategy import _input_sources

    assert "dollar_volume" not in active_formula_fields(Alpha028Native, bindings)
    assert ("target", "dollar_volume") not in _input_sources(spec)
    with_unused = dict(bindings, dollar_volume="feed:target:dollar_volume")
    spec_unused = FactorSpec(
        name="alpha28", indicator=Alpha028Native, panel_line="factor", field_bindings=with_unused
    )
    assert ("target", "dollar_volume") not in _input_sources(spec_unused)


def test_derived_adv_requires_source_binding():
    bindings = {name: "feed:target:" + name for name in ("low", "high", "close")}
    bindings["adv20"] = {"derive": "adv", "source": "dollar_volume", "window": 20}
    with pytest.raises((DatasetError, ResearchConfigError)):
        FactorSpec(
            name="alpha28", indicator=Alpha028Native, panel_line="factor", field_bindings=bindings
        )
    bindings["dollar_volume"] = "feed:target:dollar_volume"
    spec = FactorSpec(
        name="alpha28", indicator=Alpha028Native, panel_line="factor", field_bindings=bindings
    )
    from backtrader.strategies.factor_strategy import _input_sources

    assert ("target", "dollar_volume") in _input_sources(spec)


def test_direct_adv_is_optional_across_alpha_families():
    from backtrader.research.alpha101 import ALPHA_REGISTRY

    selected = [
        cls
        for cls in ALPHA_REGISTRY.values()
        if getattr(cls, "_factor_optional_derivation_fields", ())
    ]
    assert len(selected) >= 25
    for cls in selected:
        bindings = {
            field: "feed:target:" + field
            for field in cls.formula_fields
            if field != "dollar_volume"
        }
        for mode in ("native", "build"):
            FactorSpec(
                name="alpha", indicator=cls, panel_line="factor", field_bindings=bindings, mode=mode
            )


@pytest.mark.parametrize("mode", ["native", "build"])
@pytest.mark.parametrize("runonce", [False, True])
@pytest.mark.parametrize("derived", [False, True])
def test_alpha28_direct_and_derived_adv_have_expected_values(mode, runonce, derived):
    import backtrader as bt
    from backtrader.research import ResearchSpec, align_to_grid
    from backtrader.strategies.factor_strategy import FactorStrategy

    class Feed(bt.feeds.PandasData):
        lines = ("adv20", "dollar_volume")
        params = (("adv20", "adv20"), ("dollar_volume", -1))

    dates = pd.date_range("2024-01-01", periods=30, tz="UTC")
    grid = pd.DataFrame({"open_time": dates}, index=dates.rename("close_time"))
    research = ResearchSpec(
        grid=grid,
        start=dates[0],
        end=dates[-1],
        targets=("A", "B"),
        source_timezone="UTC",
        snapshot_id="adv-test",
        price_basis="synthetic",
        calendar_id="test",
        frequency="1session",
        groups={"A": "g", "B": "g"},
    )
    cerebro = bt.Cerebro(stdstats=False, runonce=runonce)
    for asset, direction in [("A", 1), ("B", -1)]:
        low = 100 + direction * np.arange(len(dates), dtype=float)
        frame = pd.DataFrame(
            {
                "open": low + 0.5,
                "high": low + 2,
                "low": low,
                "close": low + 0.5,
                "volume": 1.0,
                "openinterest": 0.0,
                "adv20": 20 + np.arange(len(dates)),
            },
            index=dates,
        )
        if derived:
            frame["dollar_volume"] = 20 + np.arange(len(dates))
        aligned = align_to_grid(frame, research, asset)
        feed = Feed(dataname=aligned.feed.p.dataname)
        feed._factor_research_alignment_v2 = aligned.feed._factor_research_alignment_v2
        cerebro.adddata(feed, name=asset)
    bindings = {name: "feed:target:" + name for name in ("low", "high", "close", "adv20")}
    bindings["dollar_volume"] = "feed:target:dollar_volume"
    if derived:
        bindings["adv20"] = {"derive": "adv", "source": "dollar_volume", "window": 20}
    spec = FactorSpec(
        name="alpha",
        indicator=Alpha028Native,
        panel_line="factor",
        field_bindings=bindings,
        mode=mode,
    )
    cerebro.addstrategy(FactorStrategy, research=research, factors={"alpha": spec})
    panel = cerebro.run()[0].get_panel()
    assert panel.factors.loc[(dates[-1], "A"), "alpha"] == pytest.approx(0.75)
    assert panel.factors.loc[(dates[-1], "B"), "alpha"] == pytest.approx(-0.25)


def test_report_real_fincore_preparation_matches_independent_pool_filter(monkeypatch, tmp_path):
    report_helpers = runpy.run_path("tests/unit/test_factor_report.py")
    original_panel = report_helpers["_dataset"]()
    pool = original_panel.universe.copy()
    pool.iloc[::2, :5] = False
    pool.iloc[1::2, 5:10] = False
    panel = FactorPanel(
        factors=original_panel.factors,
        grid=original_panel.grid,
        prices_open=original_panel.prices_open,
        prices_close=original_panel.prices_close,
        universe=pool,
        directions=original_panel.directions,
    )
    import fincore.factor_analysis.data as data

    original = data.prepare_factor_data
    captured = {}

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        captured["data"] = result.data.copy()
        return result

    monkeypatch.setattr(data, "prepare_factor_data", capture)
    write_factor_report(panel, "factor", tmp_path / "actual.html", periods=(1,), quantiles=3)
    factor = panel.factor_values("factor").copy()
    excluded = [
        (time, asset) for time, row in pool.iterrows() for asset in pool.columns if not row[asset]
    ]
    factor.loc[excluded] = np.nan
    expected = original(
        factor, panel.prices_open.shift(-1), periods=(1,), quantiles=3, max_loss=1.0
    )
    pd.testing.assert_frame_equal(captured["data"], expected.data)
    assert (tmp_path / "actual.html").is_file()


def test_derived_field_cycles_and_unknown_recipes_fail_before_strategy():
    from backtrader.research.alpha101 import Alpha047Native

    fields = {name: "feed:target:" + name for name in Alpha047Native.formula_fields}
    fields["adv20"] = {"derive": "adv", "source": "dollar_volume", "window": 20}
    fields["dollar_volume"] = {"derive": "vwap_volume", "vwap": "dollar_volume", "volume": "volume"}
    with pytest.raises(ResearchConfigError, match="cyclic factor field"):
        FactorSpec(
            name="cycle", indicator=Alpha047Native, panel_line="factor", field_bindings=fields
        )
    fields["dollar_volume"] = {"derive": "unknown"}
    with pytest.raises(ResearchConfigError, match="unknown field binding"):
        FactorSpec(
            name="unknown", indicator=Alpha047Native, panel_line="factor", field_bindings=fields
        )
