"""Base iteration-75 event feed implementing the pull protocol."""

from .. import errors
from datetime import datetime, timezone

from ..feed import DataBase
from ..utils import date2num

UTC = timezone.utc

_STATE_EOF = "EOF"
_STATE_EVENT = "event"
_STATE_BAR = "bar"
_STATE_IDLE = "idle"
EVENT = _STATE_EVENT
BAR = _STATE_BAR


class Iter75EventFeed(DataBase):
    """A DataBase whose market observations bypass ``load()`` entirely."""

    _iter75_event_feed = True

    params = ()

    def __init__(self, store=None, symbol=None, cursor=None, **kwargs):
        self._store = store
        self.symbol = symbol
        self._iter75_cursor = cursor
        self._iter75_head = None
        self._iter75_state = _STATE_IDLE
        self._iter75_opened = False
        self._iter75_closed = False
        super().__init__(dataname=symbol, **kwargs)
        self._name = symbol if symbol is not None else getattr(self, "_name", None)

    def islive(self):
        return False

    def haslivedata(self):
        return False

    def _load(self):
        return False

    def _iter75_start(self):
        if self._iter75_opened:
            return
        if self._iter75_cursor is None:
            raise errors.DataError("iter75 feed has no source cursor")
        self._iter75_cursor.open()
        self._iter75_opened = True
        self._iter75_refresh()

    def _iter75_refresh(self):
        best = self._iter75_cursor.peek()
        if best is None:
            self._iter75_head = None
            self._iter75_state = _STATE_EOF
            return
        key, _source, head = best
        self._iter75_head = (key, head)
        self._iter75_state = _STATE_BAR if head[1] == "bar" else _STATE_EVENT

    def _iter75_peek(self):
        if not self._iter75_opened:
            return _STATE_IDLE, None
        if self._iter75_state == _STATE_EVENT:
            key, head = self._iter75_head
            return _STATE_EVENT, (key, (head[2], head[1]))
        if self._iter75_state == _STATE_BAR:
            key, head = self._iter75_head
            dt = datetime.fromtimestamp(float(head[2].timestamp), tz=UTC)
            return _STATE_BAR, (key, (date2num(dt), head[2]))
        return _STATE_EOF, None

    def _iter75_pop(self):
        state, item = self._iter75_peek()
        if state in (_STATE_EOF, _STATE_IDLE):
            return state, item
        self._iter75_cursor.pop()
        self._iter75_refresh()
        return state, item

    def _iter75_commit_bar(self, dtnum, bar):
        self.forward()
        self.lines.datetime[0] = dtnum
        self.lines.close[0] = bar.close
        self.lines.low[0] = bar.low
        self.lines.high[0] = bar.high
        self.lines.open[0] = bar.open
        self.lines.volume[0] = bar.volume
        self.lines.openinterest[0] = getattr(bar, "openinterest", 0.0) or 0.0

    def stop(self):
        if not self._iter75_closed and self._iter75_opened:
            self._iter75_cursor.close()
        self._iter75_closed = True
        super().stop()
