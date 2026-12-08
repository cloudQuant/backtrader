#!/usr/bin/env python
"""Run meanrev_1m_btc_bollinger_rsi_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from meanrev_1m_btc_bollinger_rsi_strategy import MeanRevBtcBollingerRsiStrategy

if __name__ == "__main__":
    raise SystemExit(main(MeanRevBtcBollingerRsiStrategy, 'OKX BTC-USDT 1m 布林带+RSI 共振均值回归策略', Path(__file__).resolve().parent))
