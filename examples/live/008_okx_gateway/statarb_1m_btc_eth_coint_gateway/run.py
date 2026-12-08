#!/usr/bin/env python
"""Run statarb_1m_btc_eth_coint_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from statarb_1m_btc_eth_coint_strategy import StatArbBtcEthCointStrategy

if __name__ == "__main__":
    raise SystemExit(main(StatArbBtcEthCointStrategy, 'OKX BTC-ETH 1m 滚动 OLS 协整中低频统计套利策略', Path(__file__).resolve().parent))
