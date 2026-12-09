"""Core contract for a strategy-bound account book."""

import threading
from typing import Protocol


class AccountBookPort(Protocol):
    """Instance-bound access to one strategy's account-book snapshot."""

    def snapshot(self): ...
    def valuation(self, snapshot, *, marks, multipliers): ...


def strategy_financial_notification():
    """Return unavailable financial values and their per-field reasons."""
    return (
        float("nan"),
        float("nan"),
        float("nan"),
        float("nan"),
        {
            "cash": "STRATEGY_CASH_CURRENCY_REQUIRED",
            "value": "STRATEGY_VALUE_UNAVAILABLE",
            "fundvalue": "STRATEGY_FUND_VALUE_UNAVAILABLE",
            "fundshares": "STRATEGY_FUND_SHARES_UNAVAILABLE",
        },
    )


class ServiceStrategyAccountBookError(RuntimeError):
    """Finite local or SDK diagnostic for an explicit strategy book view."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or not code or not code.isascii() or len(code) > 64:
            code = "ACCOUNT_BOOK_UNAVAILABLE"
        self.code = code
        super().__init__(code)


class _UnavailableStrategyAccountBook:
    """A retired strategy binding that cannot expose account-wide values."""

    __slots__ = ()

    @staticmethod
    def _unavailable(*args, **kwargs):
        raise ServiceStrategyAccountBookError("STRATEGY_ACCOUNT_BOOK_UNAVAILABLE")

    snapshot = _unavailable
    valuation = _unavailable
    getcash = _unavailable
    getvalue = _unavailable
    getposition = _unavailable


def is_unavailable_account_book(view):
    """Whether a view is the local, resource-free retired-binding marker."""
    return type(view) is _UnavailableStrategyAccountBook


#: Serializes a strategy account-book binding with the delivery of one
#: financial callback tree (``Analyzer._notify_cashvalue`` / ``_notify_fund``),
#: so a binding made by another thread can never land between a scope check
#: and the callback it guards (iteration 60, G4). Reentrant: a callback tree
#: on the delivering thread may nest. Binders hold it only for the check and
#: the assignment; a financial callback must not wait on another thread that
#: binds an account book.
FINANCIAL_SCOPE_LOCK = threading.RLock()


def bind_account_book(strategy, view, *, require_empty=False, owner=None):
    """Bind ``view`` as ``strategy.account_book`` under the scope lock.

    A claimed binding may not be replaced by another owner.  ``require_empty``
    also refuses an existing borrowed view.
    """
    cerebro = getattr(strategy, "cerebro", None)
    if cerebro is not None and (
        getattr(cerebro, "_dynamic_universe_config", None) is not None
        or getattr(cerebro, "_history_policy", None) is not None
    ):
        from .data_lifecycle.errors import DynamicModeConfigurationError

        raise DynamicModeConfigurationError(
            "account_book is not supported when dynamic universe or history archive policy is configured"
        )
    with FINANCIAL_SCOPE_LOCK:
        namespace = object.__getattribute__(strategy, "__dict__")
        current = namespace.get("account_book")
        claim = namespace.get("_account_book_binding_claim")
        retired = is_unavailable_account_book(current)
        if retired and owner is None:
            raise RuntimeError("STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND")
        if current is not None and not retired and (require_empty or current is not view):
            raise RuntimeError("STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND")
        if owner is not None and current is view and claim is not None:
            if type(claim) is not tuple or len(claim) != 2 or claim[0] is not owner:
                raise RuntimeError("STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND")
        namespace["account_book"] = view
        if retired:
            namespace.pop("_strategy_financial_unavailable", None)
        if owner is not None and (current is None or retired):
            namespace["_account_book_binding_claim"] = (owner, view)


def unbind_account_book(strategy, view, *, owner):
    """Retire this owner's view while preserving strategy-scoped reads."""
    with FINANCIAL_SCOPE_LOCK:
        namespace = object.__getattribute__(strategy, "__dict__")
        claim = namespace.get("_account_book_binding_claim")
        if (
            type(claim) is not tuple
            or len(claim) != 2
            or claim[0] is not owner
            or claim[1] is not view
        ):
            return False
        namespace.pop("_account_book_binding_claim", None)
        if namespace.get("account_book") is view:
            namespace["account_book"] = _UnavailableStrategyAccountBook()
            namespace["_strategy_financial_unavailable"] = {
                "cash": "STRATEGY_ACCOUNT_BOOK_UNAVAILABLE",
                "value": "STRATEGY_ACCOUNT_BOOK_UNAVAILABLE",
                "fundvalue": "STRATEGY_ACCOUNT_BOOK_UNAVAILABLE",
                "fundshares": "STRATEGY_ACCOUNT_BOOK_UNAVAILABLE",
            }
            return True
        return False
