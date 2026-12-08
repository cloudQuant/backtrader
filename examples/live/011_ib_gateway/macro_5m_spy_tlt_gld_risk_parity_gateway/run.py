"""Entry point for macro_5m_spy_tlt_gld_risk_parity_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from macro_5m_spy_tlt_gld_risk_parity_strategy import Macro5mSpyTltGldRiskParityStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            Macro5mSpyTltGldRiskParityStrategy,
            "IB SPY-TLT-GLD 5m Multi-Asset Inverse-Volatility Risk-Parity Strategy",
            _HERE,
        )
    )
