"""Entry point for meanrev_1m_usdjpy_vwap_zscore_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from meanrev_1m_usdjpy_vwap_zscore_strategy import MeanRev1mUsdJpyVwapZscoreStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MeanRev1mUsdJpyVwapZscoreStrategy,
            "MT5 USDJPY 1m Rolling VWAP Z-Score Mean-Reversion Strategy",
            _HERE,
        )
    )
