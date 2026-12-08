"""Entry point for hf_tri_arb_mt5_eur_gbp_usd_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from hf_tri_arb_mt5_eur_gbp_usd_strategy import HfTriArbMt5EurGbpUsdStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            HfTriArbMt5EurGbpUsdStrategy,
            "MT5 EURUSD-GBPUSD-EURGBP Triangular Parity Arbitrage Strategy",
            _HERE,
        )
    )
