"""Entry point for cross_arb_1m_xau_xag_mint_ratio_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from cross_arb_1m_xau_xag_mint_ratio_strategy import CrossArb1mXauXagMintRatioStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            CrossArb1mXauXagMintRatioStrategy,
            "MT5 Gold-Silver (XAUUSD/XAGUSD) Mint-Ratio Statistical Arbitrage Strategy",
            _HERE,
        )
    )
