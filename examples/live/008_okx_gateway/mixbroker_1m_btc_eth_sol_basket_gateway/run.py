#!/usr/bin/env python
"""Run mixbroker_1m_btc_eth_sol_basket_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from mixbroker_1m_btc_eth_sol_basket_strategy import MixBtcEthSolBasketStrategy

if __name__ == "__main__":
    raise SystemExit(main(MixBtcEthSolBasketStrategy, 'OKX BTC/ETH/SOL 1m 截面动量多空篮子 + Tick 执行策略 (MixBroker)', Path(__file__).resolve().parent))
