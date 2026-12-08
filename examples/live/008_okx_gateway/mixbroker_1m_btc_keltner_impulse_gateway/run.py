#!/usr/bin/env python
"""Run mixbroker_1m_btc_keltner_impulse_gateway through the L3 OKX/Binance Simulated Gateway."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_client_runner import main
from mixbroker_1m_btc_keltner_impulse_strategy import MixBtcKeltnerImpulseStrategy

if __name__ == "__main__":
    raise SystemExit(main(MixBtcKeltnerImpulseStrategy, 'OKX BTC-USDT 1m Keltner 脉冲 + Tick 择时中频策略 (MixBroker)', Path(__file__).resolve().parent))
