"""Entry point for trend_1m_sol_ema_atr_breakout_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from trend_1m_sol_ema_atr_breakout_strategy import Trend1mSolEmaAtrBreakoutStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            Trend1mSolEmaAtrBreakoutStrategy,
            "Binance SOL 1m Triple-EMA + ATR Breakout Strategy",
            _HERE,
        )
    )
