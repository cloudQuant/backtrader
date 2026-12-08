"""Entry point for hf_arb_ib_spy_mes_index_basis_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from hf_arb_ib_spy_mes_index_basis_strategy import HfArbIbSpyMesIndexBasisStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            HfArbIbSpyMesIndexBasisStrategy,
            "IB SPY vs CME MES High-Frequency Index Basis Arbitrage Strategy",
            _HERE,
        )
    )
