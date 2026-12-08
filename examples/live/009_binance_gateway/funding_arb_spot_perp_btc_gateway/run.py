"""Entry point for funding_arb_spot_perp_btc_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from funding_arb_spot_perp_btc_strategy import FundingArbSpotPerpBtcStrategy
from gateway_client_runner import main

if __name__ == "__main__":
    raise SystemExit(
        main(
            FundingArbSpotPerpBtcStrategy,
            "Binance BTC Spot-Perp Cash-and-Carry Funding Arbitrage",
            _HERE,
        )
    )
