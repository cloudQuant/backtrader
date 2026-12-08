"""Entry point for mf_arb_1m_binance_okx_eth_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from mf_arb_1m_binance_okx_eth_strategy import MfArb1mBinanceOkxEthStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MfArb1mBinanceOkxEthStrategy,
            "Binance-OKX ETH 1m Medium-Frequency Arbitrage",
            _HERE,
        )
    )
