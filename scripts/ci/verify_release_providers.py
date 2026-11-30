"""Offline provider/SDK readiness smoke check with only a synthetic backend.

Run in a disposable environment with the exact candidate wheels installed.
``legacy`` is a negative control for the two historical pins. ``candidate``
checks their replacement plugin/readiness contracts for SWAP only. Neither mode
connects to a provider or proves an account or production readiness.
"""

import argparse
import importlib.metadata as metadata
import json

from bt_api_py._contracts.errors import CapabilityNotSupportedError
from bt_api_py.order_readiness_composition import readiness_normalizers, resolve_readiness_provider


class SyntheticBackend:
    def get_account_instruments(self, *args, **kwargs):
        return {"code": "0", "data": []}

    def get_exchange_info(self, *args, **kwargs):
        return {"code": "0", "data": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("legacy", "candidate"), required=True)
    args = parser.parse_args()
    expected = (
        {"bt_api_okx": "0.15.4", "bt_api_binance": "2.0.1"}
        if args.mode == "legacy"
        else {"bt_api_okx": "0.16.0.dev63", "bt_api_binance": "2.1.0.dev63"}
    )
    expected.update({"bt_api_py": "0.16.0.dev65", "bt_api_base": "0.16.0.dev64"})
    for name, version in expected.items():
        actual = metadata.version(name)
        if actual != version:
            raise AssertionError(f"{name}: expected {version}, got {actual}")
    plugins = metadata.entry_points().select(group="bt_api.plugins")
    outcomes = {}
    for name in ("okx", "binance"):
        entries = [ep for ep in plugins if ep.name == name]
        if len(entries) != 1:
            raise AssertionError(f"{name}: expected one plugin, got {len(entries)}")
        try:
            plugin = entries[0].load()
        except ModuleNotFoundError as exc:
            if args.mode != "legacy" or exc.name != "bt_api_base.gateway":
                raise
            outcomes[name] = "legacy plugin rejected: missing bt_api_base.gateway"
        else:
            if args.mode == "legacy" or not callable(plugin):
                raise AssertionError(f"{name}: unexpected plugin outcome")
            outcomes[name] = "plugin loaded"
    for venue in ("OKX", "BINANCE"):
        for market in ("SWAP", "SPOT"):
            route = f"{venue}___{market}"
            try:
                reader = resolve_readiness_provider(route)
            except CapabilityNotSupportedError:
                if args.mode == "candidate" and market == "SWAP":
                    raise
                outcomes[route] = "readiness unavailable"
                continue
            if args.mode == "legacy" or market == "SPOT":
                raise AssertionError(f"{route}: unexpected readiness provider")
            result = reader(
                SyntheticBackend(),
                route,
                "SYNTHETIC",
                1,
                margin_mode="cross",
                position_mode="net",
                account_config={},
                extra_data={},
                normalizers=readiness_normalizers(route),
            )
            if result.get("ready") is not False or result.get("execution_unproven") is not True:
                raise AssertionError(f"{route}: incomplete synthetic input did not fail closed")
            outcomes[route] = "synthetic readiness refused"
    print(json.dumps(outcomes, indent=2))


if __name__ == "__main__":
    main()
