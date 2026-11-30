"""Project a trusted Runtime sequence high-water mark into Backtrader refs."""

from bt_api_runtime.strategy_state.atomic import LiveStateError
from bt_api_runtime.strategy_state.sequence import SequenceAllocator

from backtrader.order import OrderRefError, restore_order_ref_basis

from . import _require_runtime_state


def restore_sequence_ref_basis(sequence):
    """Restore one exact Runtime allocator without changing its durable state."""
    _require_runtime_state()
    if type(sequence) is not SequenceAllocator:
        raise TypeError("sequence must be the Runtime SequenceAllocator")
    try:
        return restore_order_ref_basis(sequence.ref_high_water)
    except OrderRefError as error:
        raise LiveStateError(error.code, error.detail) from None
