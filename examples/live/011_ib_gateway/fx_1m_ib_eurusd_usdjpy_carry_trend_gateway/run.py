"""Entry point for fx_1m_ib_eurusd_usdjpy_carry_trend_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from fx_1m_ib_eurusd_usdjpy_carry_trend_strategy import Fx1mIbEurUsdUsdJpyCarryTrendStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            Fx1mIbEurUsdUsdJpyCarryTrendStrategy,
            "IB IDEALPRO EUR.USD & USD.JPY 1m Dual-Pair Carry & Momentum Strategy",
            _HERE,
        )
    )
