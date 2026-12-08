"""Entry point for mixbroker_1m_btc_eth_leadlag_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from mixbroker_1m_btc_eth_leadlag_strategy import MixBtcEthLeadLagStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MixBtcEthLeadLagStrategy,
            "Binance BTC-ETH 1m MixBroker Lead-Lag Spillover Strategy",
            _HERE,
        )
    )
