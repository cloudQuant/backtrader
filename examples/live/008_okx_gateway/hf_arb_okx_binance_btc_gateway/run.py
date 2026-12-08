#!/usr/bin/env python
"""Run hf_arb_okx_binance_btc_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from hf_arb_okx_binance_strategy import HfArbOkxBinanceStrategy

if __name__ == "__main__":
    raise SystemExit(main(HfArbOkxBinanceStrategy, 'OKX-Binance BTC-USDT 高频跨所套利策略 (Simulated Gateway)', Path(__file__).resolve().parent))
