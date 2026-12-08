"""Entry point for funding_arb_multi_perp_carry_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from funding_arb_multi_perp_carry_strategy import FundingArbMultiPerpCarryStrategy
from gateway_client_runner import main

if __name__ == "__main__":
    raise SystemExit(
        main(
            FundingArbMultiPerpCarryStrategy,
            "Binance Multi-Perp Cross-Sectional Funding Carry Arbitrage",
            _HERE,
        )
    )
