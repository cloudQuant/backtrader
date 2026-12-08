"""Entry point for mixbroker_1m_mnq_nvda_leadlag_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from mixbroker_1m_mnq_nvda_leadlag_strategy import MixBroker1mMnqNvdaLeadLagStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MixBroker1mMnqNvdaLeadLagStrategy,
            "IB CME MNQ -> NVDA 1m Lead-Lag Intrabar Spillover Strategy",
            _HERE,
        )
    )
