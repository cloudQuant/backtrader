#!/usr/bin/env python
"""Brokers Module - Order execution and portfolio management.

This module provides broker implementations for order execution and
portfolio management. Brokers handle order routing, position tracking,
cash management, and trade history.

Available Brokers:
    - BackBroker: Built-in backtesting broker.
    - TickBroker: Tick and order book matching backtesting broker.
    - BtApiBroker: Unified bt_api_py live trading broker.

Example:
    Setting the broker in cerebro:
    >>> cerebro = bt.Cerebro()
    >>> cerebro.setbroker(bt.brokers.BackBroker())
"""

import os as _os

from backtrader.brokers.bbroker import BackBroker as BackBroker
from backtrader.brokers.bbroker import BrokerBack as BrokerBack

# The modules below should/must define __all__ with the objects wishes
# or prepend an "_" (underscore) to private classes/variables


if _os.environ.get("BACKTRADER_LIGHT_IMPORT", "").strip().lower() not in {
    "1",
    "true",
    "yes",
    "on",
}:
    from backtrader.brokers.btapibroker import BtApiBroker as BtApiBroker
    from backtrader.brokers.btapibroker import BaseBtApiBroker as BaseBtApiBroker
    from backtrader.brokers.btapibroker.direct_btapi_broker import DirectBtApiBroker as DirectBtApiBroker
    from backtrader.brokers.btapibroker.gateway_btapi_broker import GatewayBtApiBroker as GatewayBtApiBroker
    from backtrader.brokers.mixbroker import MixBroker as MixBroker
    from backtrader.brokers.tickbroker import TickBroker as TickBroker
