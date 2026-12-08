"""Entry point for mf_arb_1m_qqq_mnq_tech_basis_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from mf_arb_1m_qqq_mnq_tech_basis_strategy import MfArb1mQqqMnqTechBasisStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MfArb1mQqqMnqTechBasisStrategy,
            "IB QQQ vs CME MNQ 1m Medium-Frequency Tech Basis Arbitrage Strategy",
            _HERE,
        )
    )
