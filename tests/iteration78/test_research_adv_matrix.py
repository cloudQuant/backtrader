"""Real Alpha101 binding parity for precomputed and derived ADV inputs."""

import numpy as np
import pandas as pd
import pytest

import backtrader as bt
from backtrader.research import FactorSpec, align_to_grid
from backtrader.research.alpha101 import ALPHA_REGISTRY
from backtrader.strategies.factor_strategy import FactorStrategy
from tests.unit.test_factor_research_representatives import _frames, _research_spec

_FACTORS = {
    alpha_id: cls
    for alpha_id, cls in ALPHA_REGISTRY.items()
    if getattr(cls, "_factor_optional_derivation_fields", ())
}
_ADV_FIELDS = tuple(
    sorted(
        {
            alias
            for cls in _FACTORS.values()
            for alias in cls.formula_fields
            if alias.startswith("adv") and alias[3:].isdigit()
        }
    )
)
_COMMON_FIELDS = ("vwap", "cap", "sector", "industry", "subindustry")


class _DirectFeed(bt.feeds.PandasData):
    lines = _COMMON_FIELDS + _ADV_FIELDS
    params = tuple((name, name) for name in lines)


class _DerivedFeed(bt.feeds.PandasData):
    lines = _COMMON_FIELDS + ("dollar_volume",)
    params = tuple((name, name) for name in lines)


def _run(frames, mode, direct, factor_ids):
    research = _research_spec(frames)
    cerebro = bt.Cerebro(stdstats=False, runonce=True)
    for asset, frame in frames.items():
        aligned = align_to_grid(frame, research, asset)
        feed = (_DirectFeed if direct else _DerivedFeed)(dataname=aligned.feed.p.dataname)
        feed._factor_research_alignment_v2 = aligned.feed._factor_research_alignment_v2
        cerebro.adddata(feed, name=asset)
    factors = {}
    for alpha_id in factor_ids:
        cls = _FACTORS[alpha_id]
        bindings = {}
        for field in cls.formula_fields:
            if field == "dollar_volume" and direct:
                continue
            if field.startswith("adv") and field[3:].isdigit() and not direct:
                bindings[field] = {
                    "derive": "adv",
                    "source": "dollar_volume",
                    "window": int(field[3:]),
                }
            else:
                bindings[field] = "feed:target:" + field
        name = "alpha%d" % alpha_id
        factors[name] = FactorSpec(
            name=name, indicator=cls, panel_line="factor", field_bindings=bindings, mode=mode
        )
    cerebro.addstrategy(FactorStrategy, research=research, factors=factors)
    return cerebro.run()[0].get_panel().factors


@pytest.mark.slow
@pytest.mark.parametrize("mode", ["native", "build"])
@pytest.mark.parametrize(
    "factor_ids",
    [tuple(_FACTORS)[i : i + 5] for i in range(0, len(_FACTORS), 5)],
    ids=lambda group: "-".join(str(value) for value in group),
)
def test_all_alpha_adv_precomputed_matches_derived(mode, factor_ids):
    assert len(_FACTORS) == 45
    source = _frames(periods=500)
    # Use a real earlier prehistory to make direct ADV available at the first
    # study bar. Derived ADV sees only the 320-bar study window.
    direct, derived = {}, {}
    for asset, full in source.items():
        precomputed = full.copy()
        for alias in _ADV_FIELDS:
            precomputed[alias] = full.dollar_volume.rolling(int(alias[3:])).mean()
        direct[asset] = precomputed.iloc[-320:].drop(columns="dollar_volume")
        derived[asset] = full.iloc[-320:].copy()
    direct_values = _run(direct, mode, True, factor_ids)
    derived_values = _run(derived, mode, False, factor_ids)
    assert direct_values.index.equals(derived_values.index)
    for alpha_id in factor_ids:
        name = "alpha%d" % alpha_id
        left = direct_values[name].to_numpy()
        right = derived_values[name].to_numpy()
        common = np.isfinite(left) & np.isfinite(right)
        assert common.any(), "%s has no finite common observation" % name
        np.testing.assert_allclose(
            left[common], right[common], rtol=1e-7, atol=1e-8, err_msg="%s %s" % (mode, name)
        )
        # Availability on the derived side must never suppress the direct
        # factor at the same point; early direct values may also be valid.
        assert np.all(~np.isfinite(right) | np.isfinite(left)), name
