"""Self-contained backtest cash-settled option commission & seller margin model."""

from __future__ import annotations

import math

from ..comminfo import CommInfoBase
from ..parameters import BoolParam, Float, ParameterDescriptor


class BacktestOptionCommInfo(CommInfoBase):
    """Backtest cash-settled option CommInfo (strictly isolated from OptionPremiumCommInfo).

    Does NOT define ``getpremiumvalue`` (leaving ``OptionPremiumCommInfo``'s live/SDK
    short-selling guard completely intact), requires ``BackBroker(shortcash=True)``,
    and exposes ``seller_margin_per_contract(price)`` for explicit reservation in
    ``BackBroker._reserved_option_margin`` and batch propagation in ``check_submitted``.
    """

    _requires_shortcash: bool = True
    _is_backtest_option_comminfo: bool = True

    stocklike = ParameterDescriptor(default=True, type_=bool)
    commtype = ParameterDescriptor(default=CommInfoBase.COMM_FIXED, type_=int)
    percabs = BoolParam(default=True, doc="Percentage commissions are absolute ratios")
    mult = ParameterDescriptor(
        default=1.0,
        type_=float,
        validator=Float(min_val=0.001),
        doc="Contract multiplier",
    )
    seller_margin = ParameterDescriptor(
        default=100.0,
        type_=float,
        validator=Float(min_val=0.0),
        doc="Fixed seller margin reserved per short contract",
    )
    seller_margin_ratio = ParameterDescriptor(
        default=0.0,
        type_=float,
        validator=Float(min_val=0.0),
        doc="Optional dynamic margin component: seller_margin + price * mult * seller_margin_ratio",
    )
    settle_commission = ParameterDescriptor(
        default=0.0,
        type_=float,
        validator=Float(min_val=0.0),
        doc="Settlement commission per contract (COMM_FIXED) or notional ratio (COMM_PERC)",
    )
    credit_premium_toward_margin = BoolParam(
        default=True,
        doc="Whether received short premium increases cash prior to available_cash >= 0 check",
    )

    def __init__(self, **kwargs: object) -> None:
        if kwargs.get("stocklike") is False:
            raise ValueError("BacktestOptionCommInfo requires stocklike=True")
        kwargs.setdefault("stocklike", True)
        if "commtype" not in kwargs or kwargs["commtype"] is None:
            kwargs["commtype"] = CommInfoBase.COMM_FIXED
        kwargs.setdefault("percabs", True)
        super().__init__(**kwargs)

    def seller_margin_per_contract(self, price: float) -> float:
        """Compute explicit seller margin frozen per short contract."""
        p = float(price)
        if not math.isfinite(p) or p < 0.0:
            raise ValueError(f"Option price must be finite and non-negative, got {price!r}")
        fixed_margin = float(self.get_param("seller_margin") or 0.0)
        ratio = float(self.get_param("seller_margin_ratio") or 0.0)
        return fixed_margin + p * float(self._mult) * ratio

    def getvaluesize(self, size: float, price: float) -> float:
        """Return signed option market value: +long asset, -short liability."""
        return float(size) * float(price) * float(self._mult)

    def getvalue(self, position: object, price: float) -> float:
        """Return signed option market value for a Position."""
        pos_size = float(getattr(position, "size", 0.0))
        return pos_size * float(price) * float(self._mult)

    def getoperationcost(self, size: float, price: float) -> float:
        """Return buyer cash outlay or seller margin requirement."""
        s = float(size)
        p = float(price)
        if s >= 0.0:
            return s * p * float(self._mult)
        return abs(s) * self.seller_margin_per_contract(p)

    def _resolve_commission_rate(self, role: object = None) -> float:
        role_text = str(role or "").strip().lower()
        if role_text in {"settle", "settlement"}:
            settle_comm = self.get_param("settle_commission")
            if settle_comm is not None:
                return float(settle_comm)
        return float(super()._resolve_commission_rate(role))

    def _getcommission(
        self, size: float, price: float, pseudoexec: bool, role: object = None
    ) -> float:
        _ = pseudoexec
        rate = self._resolve_commission_rate(role)
        if self._commtype == self.COMM_PERC:
            return abs(float(size)) * float(price) * float(self._mult) * rate
        return abs(float(size)) * rate
