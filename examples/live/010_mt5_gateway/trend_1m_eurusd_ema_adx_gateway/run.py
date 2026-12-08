"""Entry point for trend_1m_eurusd_ema_adx_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from trend_1m_eurusd_ema_adx_strategy import Trend1mEurUsdEmaAdxStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            Trend1mEurUsdEmaAdxStrategy,
            "MT5 EURUSD 1m Triple-EMA + ADX Trend-Following Strategy",
            _HERE,
        )
    )
