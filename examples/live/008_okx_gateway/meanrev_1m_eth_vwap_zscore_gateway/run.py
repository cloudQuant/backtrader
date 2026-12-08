#!/usr/bin/env python
"""Run meanrev_1m_eth_vwap_zscore_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from meanrev_1m_eth_vwap_zscore_strategy import MeanRevEthVwapZScoreStrategy

if __name__ == "__main__":
    raise SystemExit(main(MeanRevEthVwapZScoreStrategy, 'OKX ETH-USDT 1m 滚动 VWAP Z-Score 均值回归策略', Path(__file__).resolve().parent))
