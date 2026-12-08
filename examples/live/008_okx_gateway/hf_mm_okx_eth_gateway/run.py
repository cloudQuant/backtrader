#!/usr/bin/env python
"""Run hf_mm_okx_eth_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from hf_mm_okx_eth_strategy import HfMarketMakingEthStrategy

if __name__ == "__main__":
    raise SystemExit(main(HfMarketMakingEthStrategy, 'OKX ETH-USDT 高频双边做市策略 (Avellaneda-Stoikov Simulated)', Path(__file__).resolve().parent))
