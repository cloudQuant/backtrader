"""I77-03 import probe. Each invocation measures one scenario in a fresh process.

Example: python tests/iter77/tools/i77_import_probe.py --scenario orders
Use --light for the historical light-import setting. JSON includes scenario errors
and all classified modules, including those loaded before an error.
"""

import argparse
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback
import types

# Package names are boundary-matched; ordinary core execution is not a live package.
LIVE_PREFIXES = (
    "backtrader.execution",
    "backtrader.service",
    "backtrader.live_state",
    "backtrader.live_trading",
    "backtrader.factor_execution",
    "backtrader.brokers.btapi_state",
    "backtrader.brokers.btapi_factor",
    "backtrader.brokers.btapi_sessions",
    "backtrader.stores.btapistore",
    "backtrader.brokers.btapibroker",
    "backtrader.feeds.btapifeed",
    "backtrader.stores.base_btapi_store",
    "backtrader.stores.direct_btapi_store",
    "backtrader.stores.gateway_btapi_store",
    "backtrader.stores.service_readonly_store",
    "backtrader.brokers.base_btapi_broker",
    "backtrader.brokers.direct_btapi_broker",
    "backtrader.brokers.gateway_btapi_broker",
    "backtrader.feeds.base_btapi_feed",
    "backtrader.feeds.direct_btapi_feed",
    "backtrader.feeds.gateway_btapi_feed",
    "backtrader.feeds.replay_btapi_feed",
    "backtrader.research.live_cohort",
    "backtrader.research.live_capacity",
)
# Explicit Runtime run controls remain visible separately; Runtime modules
# also count as live/SDK imports for the implicit-import gate.
RUNTIME_CONTROL_PREFIXES = ("bt_api_runtime.run_control",)
SCENARIOS = (
    "import",
    "empty_run",
    "orders",
    "multi_feed",
    "strategy_dir",
    "sizer",
    "account_consumers",
)


def is_live_module(name):
    """Classify known BT live namespaces and all top-level bt_api_* packages."""
    top = name.partition(".")[0]
    return top.startswith("bt_api_") or any(
        name == prefix or name.startswith(prefix + ".") for prefix in LIVE_PREFIXES
    )


def live_modules(modules):
    return sorted(name for name in modules if is_live_module(name))


def runtime_control_modules(modules):
    return sorted(name for name in modules if any(
        name == prefix or name.startswith(prefix + ".") for prefix in RUNTIME_CONTROL_PREFIXES
    ))


def run_scenario(bt, scenario):
    if scenario == "import":
        return
    cerebro = bt.Cerebro(stdstats=False)
    if scenario == "empty_run":
        cerebro.run()
        return

    import datetime
    from backtrader.feed import DataBase

    class ListData(DataBase):
        def start(self):
            super().start()
            self.index = 0

        def _load(self):
            if self.index == 5:
                return False
            when = datetime.datetime(2020, 1, 1) + datetime.timedelta(days=self.index)
            self.lines.datetime[0] = bt.date2num(when)
            for line in (
                self.lines.open,
                self.lines.high,
                self.lines.low,
                self.lines.close,
            ):
                line[0] = 100.0
            self.lines.volume[0] = 100.0
            self.lines.openinterest[0] = 0.0
            self.index += 1
            return True

    class Exercise(bt.Strategy):
        def __init__(self):
            self.notifications = []
            self.order = None

        def next(self):
            if scenario == "orders":
                if len(self) == 1:
                    self.order = self.buy(size=1, exectype=bt.Order.Limit, price=1)
                elif len(self) == 2:
                    self.cancel(self.order)
            elif scenario in ("sizer", "strategy_dir") and len(self) == 1:
                self.buy()

        def notify_order(self, order):
            self.notifications.append(order.status)

    cerebro.adddata(ListData())
    if scenario == "multi_feed":
        cerebro.adddata(ListData())
    if scenario == "sizer":
        cerebro.addsizer(bt.sizers.FixedSize, stake=1)
    if scenario == "account_consumers":
        from backtrader.analyzers.drawdown import DrawDown
        from backtrader.observers.broker import Broker

        cerebro.addanalyzer(DrawDown)
        cerebro.addobserver(Broker)
    cerebro.addstrategy(Exercise)
    if scenario == "strategy_dir":
        with tempfile.TemporaryDirectory(prefix="i77_probe_") as directory:
            try:
                bt.brokers.BackBroker(strategy_dir=directory)
            except TypeError as exc:
                assert "strategy_dir" in str(exc)
            else:
                raise AssertionError("BackBroker accepted retired strategy_dir")
            cerebro.run()
            assert not os.listdir(directory)
    else:
        strategies = cerebro.run()
        if scenario == "orders":
            statuses = strategies[0].notifications
            assert bt.Order.Submitted in statuses and bt.Order.Canceled in statuses, statuses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="import")
    parser.add_argument("--light", action="store_true")
    parser.add_argument("--inject", choices=("bt", "sdk"))
    parser.add_argument("--import-module", help="import a real module as a negative control")
    parser.add_argument(
        "--require-clean", action="store_true", help="exit nonzero for any live module hit"
    )
    args = parser.parse_args()
    if args.light:
        os.environ["BACKTRADER_LIGHT_IMPORT"] = "1"
    else:
        os.environ.pop("BACKTRADER_LIGHT_IMPORT", None)
    # Repository source, independent of the invocation's working directory.
    repo = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(repo))
    before = set(sys.modules)
    error = None
    source = None
    try:
        if args.inject:
            name = {
                "bt": "backtrader.brokers.btapi_state.i77_injected",
                "sdk": "bt_api_runtime.i77_injected",
            }[args.inject]
            sys.modules[name] = types.ModuleType(name)
        import backtrader as bt

        source = getattr(bt, "__file__", None)
        if args.import_module:
            importlib.import_module(args.import_module)
        run_scenario(bt, args.scenario)
    except Exception:
        error = traceback.format_exc()
    baseline_hits = live_modules(before)
    new_hits = live_modules(set(sys.modules) - before)
    report = {
        "scenario": args.scenario,
        "light": args.light,
        "interpreter": sys.executable,
        "source": source,
        "limitations": (
            ["account consumers use an unbound account book"]
            if args.scenario == "account_consumers"
            else ["this measures only the selected scenario, not the full G4 matrix"]
        ),
        "baseline_hits": baseline_hits,
        "new_hits": new_hits,
        "runtime_control_hits": runtime_control_modules(sys.modules),
        "hits": sorted(set(baseline_hits) | set(new_hits)),
        "error": error,
    }
    print(json.dumps(report, sort_keys=True))
    return int(error is not None or (args.require_clean and bool(report["hits"])))


if __name__ == "__main__":
    raise SystemExit(main())
