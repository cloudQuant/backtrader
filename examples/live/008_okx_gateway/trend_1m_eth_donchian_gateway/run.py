#!/usr/bin/env python
"""Run trend_1m_eth_donchian_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from trend_1m_eth_donchian_strategy import TrendEthDonchianStrategy

if __name__ == "__main__":
    raise SystemExit(main(TrendEthDonchianStrategy, 'OKX ETH-USDT 1m Donchian 通道突破趋势跟踪策略', Path(__file__).resolve().parent))
