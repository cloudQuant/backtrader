"""Availability of account-denominated Trade economics.

A legacy Trade has no status field and retains its original numeric contract.
Version 1 explicitly marks unavailable commission and/or PnL; its values are
not inferred from native-currency fees or the internal arithmetic placeholder.
"""

_MISSING = object()


def availability(trade):
    """Return ``(commission_available, pnl_available)``; malformed status fails closed."""
    status = getattr(trade, "economic_status", _MISSING)
    if status is _MISSING:
        return True, True
    if (
        type(status) is not dict
        or set(status) != {"version", "commission_available", "pnl_available"}
        or type(status["version"]) is not int
        or status["version"] != 1
        or type(status["commission_available"]) is not bool
        or type(status["pnl_available"]) is not bool
    ):
        return False, False
    return status["commission_available"], status["pnl_available"]


def mark_from_order(trade, order):
    """Keep unavailable economics sticky across all fills of a Trade."""
    info = getattr(order, "info", None)
    getter = getattr(info, "get", None)
    if not callable(getter):
        return
    commission, pnl = availability(trade)
    commission = commission and not bool(getter("execution_commission_unavailable", False))
    pnl = pnl and not bool(getter("execution_pnl_unavailable", False))
    if not commission or not pnl:
        trade.economic_status = {
            "version": 1,
            "commission_available": commission,
            "pnl_available": pnl,
        }


def notification_copy(trade):
    """Return a Trade copy with unavailable public financial values as ``None``."""
    from copy import copy

    snapshot = copy(trade)
    commission, pnl = availability(snapshot)
    if getattr(trade, "economic_status", _MISSING) is not _MISSING:
        # Isolate the new status from the canonical Trade. Malformed metadata
        # must stay unavailable rather than becoming a legacy known value.
        status = trade.economic_status
        if (
            type(status) is dict
            and set(status) == {"version", "commission_available", "pnl_available"}
            and type(status["version"]) is int
            and status["version"] == 1
            and type(status["commission_available"]) is bool
            and type(status["pnl_available"]) is bool
        ):
            snapshot.economic_status = dict(status)
        else:
            snapshot.economic_status = {
                "version": 1,
                "commission_available": False,
                "pnl_available": False,
            }
    if not commission:
        snapshot.commission = None
    if not pnl:
        snapshot.pnl = None
    if not commission or not pnl:
        snapshot.pnlcomm = None
    return snapshot


def order_notification_view(order):
    """Hide unavailable account amounts in callbacks without altering live state."""
    info = getattr(order, "info", None)
    getter = getattr(info, "get", None)
    if not callable(getter):
        return order
    commission = not bool(getter("execution_commission_unavailable", False))
    pnl = not bool(getter("execution_pnl_unavailable", False))
    if commission and pnl:
        return order
    from copy import copy

    snapshot = copy(order)
    snapshot.executed = copy(order.executed)
    # Order.clone retains the original info mapping. Do not let a callback
    # clear the live order's unavailable flags through the presentation view.
    snapshot.info = copy(info)
    # OrderData.clone shares execution bits with the live order. Copy each
    # bit before hiding account-denominated placeholders from callbacks, so
    # Strategy bookkeeping and later fills keep their numeric internal state.
    exbits = order.executed.exbits
    clone_window = getattr(exbits, "clone_visible_window", None)
    if callable(clone_window):
        (
            snapshot.executed.exbits,
            snapshot.executed.p1,
            snapshot.executed.p2,
        ) = clone_window(
            order.executed.p1,
            order.executed.p2,
            mask_comm=not commission,
            mask_pnl=not pnl,
        )
    else:
        bits = []
        for bit in exbits:
            visible = copy(bit)
            if not commission:
                visible.closedcomm = visible.openedcomm = visible.comm = None
            if not pnl:
                visible.pnl = None
            bits.append(visible)
        snapshot.executed.exbits = type(exbits)(bits)
    if not commission:
        snapshot.executed.comm = None
    if not pnl:
        snapshot.executed.pnl = None
    return snapshot
