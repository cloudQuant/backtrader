#!/usr/bin/env python
"""Run trend_1m_btc_ema_adx_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from trend_1m_btc_ema_adx_strategy import TrendBtcEmaAdxStrategy

if __name__ == "__main__":
    raise SystemExit(main(TrendBtcEmaAdxStrategy, 'OKX BTC-USDT 1m EMA+ADX+ATR 趋势跟踪策略', Path(__file__).resolve().parent))
