"""Entry point for hf_mm_binance_btc_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from hf_mm_binance_btc_strategy import HfMmBinanceBtcStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            HfMmBinanceBtcStrategy,
            "Binance BTC High-Frequency Post-Only Market Maker",
            _HERE,
        )
    )
