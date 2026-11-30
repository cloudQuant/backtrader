"""Regressions for parameter ownership, validation and constructor dispatch."""

import datetime as dt
import gc
import threading
import weakref

import pytest

import backtrader as bt
from backtrader.metabase import ParamsMixin, is_class_type
from backtrader.parameters import Int, ParameterDescriptor, ParameterManager, ParameterizedBase


def test_legacy_mutable_defaults_are_isolated_but_resources_and_overrides_are_shared():
    lock = threading.Lock()
    default = {"nested": [[1]], "lock": lock}

    class Example(ParamsMixin):
        params = (("options", default),)

    first, second = Example(), Example()
    first.p.options["nested"][0].append(2)
    assert second.p.options["nested"] == [[1]]
    assert default["nested"] == [[1]]
    assert first.p.options["lock"] is second.p.options["lock"] is lock
    explicit = {"nested": []}
    assert Example(options=explicit).p.options is explicit


def test_descriptor_mutable_defaults_and_reset():
    lock = threading.Lock()
    default = {"items": [[1]], "lock": lock}

    class Example(ParameterizedBase):
        options = ParameterDescriptor(default=default)

    first, second = Example(), Example()
    first.options["items"][0].append(2)
    assert second.options["items"] == [[1]]
    assert default["items"] == [[1]]
    assert first.options["lock"] is lock
    del first.options
    assert first.options["items"] == [[1]]
    explicit = {"items": []}
    assert Example(options=explicit).options is explicit


def test_mixin_passes_optional_required_and_positional_only_arguments():
    class Optional(ParamsMixin):
        def __init__(self, value=3):
            self.value = value

    class Required(ParamsMixin):
        def __init__(self, value, /):
            self.value = value

    assert Optional(99).value == 99
    assert Optional().value == 3
    assert Required(99).value == 99
    with pytest.raises(TypeError):
        Required()
    with pytest.raises(TypeError):
        Optional(1, 2)


def test_constructor_typeerror_is_not_retried():
    calls = []

    class Example(ParamsMixin):
        def __init__(self, value=3):
            calls.append(value)
            raise TypeError("missing required positional argument inside")

    with pytest.raises(TypeError, match="inside"):
        Example(99)
    assert calls == [99]


def test_class_type_cache_does_not_keep_dynamic_class_alive():
    class DynamicIndicator:
        pass

    assert is_class_type(DynamicIndicator, "Indicator")
    reference = weakref.ref(DynamicIndicator)
    del DynamicIndicator
    gc.collect()
    assert reference() is None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("False", False),
        ("false", False),
        ("True", True),
        ("true", True),
        (False, False),
        (True, True),
        (0, False),
        (1, True),
    ],
)
def test_cerebro_and_descriptor_boolean_paths(value, expected):
    cerebro = bt.Cerebro(runonce=value, preload=value)
    assert cerebro.p.runonce is expected
    assert cerebro.p.preload is expected
    cerebro.p.runonce = value
    assert cerebro.runonce is expected
    cerebro.preload = value
    assert cerebro.p.preload is expected


def test_false_text_selects_unpreloaded_step_execution_with_default_observers():
    import pandas as pd

    called = []

    class Strategy(bt.Strategy):
        def next(self):
            called.append((self.cerebro._dopreload, self.cerebro._dorunonce))

    data = pd.DataFrame(
        {"open": [1, 2], "high": [1, 2], "low": [1, 2], "close": [1, 2], "volume": [1, 1]},
        index=pd.to_datetime([dt.date(2020, 1, 1), dt.date(2020, 1, 2)]),
    )
    cerebro = bt.Cerebro(runonce="False", preload="False")
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(Strategy)
    cerebro.run()
    assert called == [(False, False), (False, False)]


def test_line_data_is_consumed_but_additional_constructor_argument_is_forwarded():
    import pandas as pd

    class Example(bt.Indicator):
        lines = ("output",)

        def __init__(self, offset=3):
            self.offset = offset
            self.lines.output = self.data

    class Strategy(bt.Strategy):
        def __init__(self):
            self.indicator = Example(self.data, 7)

    data = pd.DataFrame(
        {"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]},
        index=pd.to_datetime([dt.date(2020, 1, 1)]),
    )
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(Strategy)
    # A non-line positional argument reaches the constructor, rather than
    # being discarded because the constructor also has a default.
    strategy = cerebro.run()[0]
    assert strategy.indicator.offset == 7


def test_strategy_gets_user_positional_argument_after_injected_feeds():
    import pandas as pd

    class Strategy(bt.Strategy):
        def __init__(self, choice=3):
            self.choice = choice

    data = pd.DataFrame(
        {"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]},
        index=pd.to_datetime([dt.date(2020, 1, 1)]),
    )
    cerebro = bt.Cerebro()
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(Strategy, 99)
    assert cerebro.run()[0].choice == 99


def test_strategy_defaults_are_not_shared_between_instances():
    import pandas as pd

    default = {"nested": []}

    class Strategy(bt.Strategy):
        params = (("settings", default),)

    data = pd.DataFrame(
        {"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]},
        index=pd.to_datetime([dt.date(2020, 1, 1)]),
    )
    cerebro = bt.Cerebro()
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(Strategy)
    cerebro.addstrategy(Strategy)
    first, second = cerebro.run()
    first.p.settings["nested"].append(1)
    assert second.p.settings == {"nested": []}
    assert default == {"nested": []}


def test_invalid_boolean_is_rejected_on_all_paths():
    with pytest.raises((ValueError, TypeError)):
        bt.Cerebro(runonce="no")
    cerebro = bt.Cerebro()
    for setter in (
        lambda: setattr(cerebro.p, "runonce", "no"),
        lambda: setattr(cerebro, "runonce", "no"),
    ):
        with pytest.raises((ValueError, TypeError)):
            setter()


def test_manager_validates_initial_and_non_atomic_updates():
    desc = {
        "a": ParameterDescriptor(default=1, type_=int, validator=Int(0, 10)),
        "b": ParameterDescriptor(default=2, type_=int, validator=Int(0, 10)),
    }
    with pytest.raises(ValueError):
        ParameterManager(desc, {"a": 99})
    manager = ParameterManager(desc)
    with pytest.raises(ValueError):
        manager.update({"a": 3, "b": 99}, validate_all=False)
    assert manager.get("a") == 3 and manager.get("b") == 2
    with pytest.raises(ValueError):
        manager.update({"a": 4, "b": 99}, validate_all=True)
    assert manager.get("a") == 3 and manager.get("b") == 2
    with pytest.raises((ValueError, TypeError)):
        manager.update({"a": "invalid"}, validate_all=False)


def test_required_inherited_and_invalid_defaults_fail_before_return():
    class Parent(ParameterizedBase):
        name = ParameterDescriptor(type_=str, required=True)

    class Child(Parent):
        pass

    for value in ({}, {"name": None}):
        with pytest.raises(ValueError):
            Child(**value)
    assert Child(name="ok").name == "ok"

    class Valid(ParameterizedBase):
        name = ParameterDescriptor(default="ok", type_=str, required=True)

    class Invalid(ParameterizedBase):
        count = ParameterDescriptor(default=20, type_=int, validator=Int(0, 10))

    assert Valid().name == "ok"
    with pytest.raises(ValueError):
        Invalid()
    assert Invalid(count=3).count == 3
