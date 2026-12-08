"""Entry point for mixbroker_1m_fx_cfd_macro_basket_gateway."""

from __future__ import annotations

from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gateway_client_runner import main
from mixbroker_1m_fx_cfd_macro_basket_strategy import MixBroker1mFxCfdMacroBasketStrategy

if __name__ == "__main__":
    raise SystemExit(
        main(
            MixBroker1mFxCfdMacroBasketStrategy,
            "MT5 FX + CFD Cross-Asset Macro Risk-On/Risk-Off Intrabar Strategy",
            _HERE,
        )
    )
