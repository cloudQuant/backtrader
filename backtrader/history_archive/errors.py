"""Exception hierarchy for bounded order/fill/trade history archive (Iteration 52)."""

from __future__ import annotations


class HistoryArchiveError(RuntimeError):
    """Base runtime error for order/trade history archiving and readback."""


class ArchivedHistoryAccessError(RuntimeError):
    """Raised on direct subscript/len/iteration over trimmed exbits or Trade.history."""


class HistoryCursorError(ValueError):
    """Raised when a pagination cursor token is malformed or fails filter/run_id binding."""


class UnverifiableHistoryDatabaseError(HistoryArchiveError):
    """Raised when Transaction 0 cannot initialize run_meta or DB header is unreadable."""

    code: str = "UNVERIFIABLE_DB"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")
