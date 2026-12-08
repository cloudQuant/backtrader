"""Entry point for statarb_1m_nvda_msft_coint_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from statarb_1m_nvda_msft_coint_strategy import StatArb1mNvdaMsftCointStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            StatArb1mNvdaMsftCointStrategy,
            "IB NVDA vs MSFT 1m Rolling OLS Cointegration Pair Arbitrage Strategy",
            _HERE,
        )
    )
