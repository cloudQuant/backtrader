#!/usr/bin/env python
"""Run mixbroker_1m_eth_macd_pullback_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from mixbroker_1m_eth_macd_pullback_strategy import MixEthMacdPullbackStrategy

if __name__ == "__main__":
    raise SystemExit(main(MixEthMacdPullbackStrategy, 'OKX ETH-USDT 1m EMA/MACD + Tick 回调入场中频策略 (MixBroker)', Path(__file__).resolve().parent))
