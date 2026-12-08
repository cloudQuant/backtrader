"""Entry point for carry_1m_fx_g10_swap_yield_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from carry_1m_fx_g10_swap_yield_strategy import Carry1mFxG10SwapYieldStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            Carry1mFxG10SwapYieldStrategy,
            "MT5 G10 FX Overnight Swap Carry + Momentum Filter Strategy",
            _HERE,
        )
    )
