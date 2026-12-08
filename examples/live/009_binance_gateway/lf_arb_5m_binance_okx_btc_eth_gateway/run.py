"""Entry point for lf_arb_5m_binance_okx_btc_eth_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from lf_arb_5m_binance_okx_btc_eth_strategy import LfArb5mBinanceOkxBtcEthStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            LfArb5mBinanceOkxBtcEthStrategy,
            "Binance-OKX 5m Low-Frequency Structural Arbitrage",
            _HERE,
        )
    )
