"""Entry point for meanrev_1m_eth_rsi_bb_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from meanrev_1m_eth_rsi_bb_strategy import MeanRev1mEthRsiBbStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MeanRev1mEthRsiBbStrategy,
            "Binance ETH 1m Bollinger + RSI Mean Reversion Strategy",
            _HERE,
        )
    )
