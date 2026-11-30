"""Base iteration-75 event feed implementing the pull protocol."""

from datetime import datetime, timezone

from .. import errors
from ..feed import DataBase
from ..utils import date2num

UTC = timezone.utc

_STATE_EOF = "EOF"
_STATE_EVENT = "event"
_STATE_BAR = "bar"
_STATE_IDLE = "idle"
EVENT = _STATE_EVENT
BAR = _STATE_BAR


class EventFeed(DataBase):
    """A DataBase whose market observations bypass ``load()`` entirely."""

    _is_event_feed = True

    params = ()

    def __init__(self, store=None, symbol=None, cursor=None, **kwargs):
        self._store = store
        self.symbol = symbol
        self._source_cursor = cursor
        self._source_head = None
        self._source_state = _STATE_IDLE
        self._source_opened = False
        self._source_closed = False
        super().__init__(dataname=symbol, **kwargs)
        self._name = symbol if symbol is not None else getattr(self, "_name", None)

    def islive(self):
        return False

    def haslivedata(self):
        return False

    def _load(self):
        return False

    def _start_event_source(self):
        if self._source_opened:
            return
        if self._source_cursor is None:
            raise errors.DataError("iter75 feed has no source cursor")
        self._source_cursor.open()
        self._source_opened = True
        self._refresh_event_state()

    def _refresh_event_state(self):
        best = self._source_cursor.peek()
        if best is None:
            self._source_head = None
            self._source_state = _STATE_EOF
            return
        key, _source, head = best
        self._source_head = (key, head)
        self._source_state = _STATE_BAR if head[1] == "bar" else _STATE_EVENT

    def _peek_event(self):
        if not self._source_opened:
            return _STATE_IDLE, None
        if self._source_state == _STATE_EVENT:
            key, head = self._source_head
            return _STATE_EVENT, (key, (head[2], head[1]))
        if self._source_state == _STATE_BAR:
            key, head = self._source_head
            dt = datetime.fromtimestamp(float(head[2].timestamp), tz=UTC)
            return _STATE_BAR, (key, (date2num(dt), head[2]))
        return _STATE_EOF, None

    def _pop_event(self):
        state, item = self._peek_event()
        if state in (_STATE_EOF, _STATE_IDLE):
            return state, item
        self._source_cursor.pop()
        self._refresh_event_state()
        return state, item

    def _commit_bar(self, dtnum, bar):
        self.forward()
        self.lines.datetime[0] = dtnum
        self.lines.close[0] = bar.close
        self.lines.low[0] = bar.low
        self.lines.high[0] = bar.high
        self.lines.open[0] = bar.open
        self.lines.volume[0] = bar.volume
        self.lines.openinterest[0] = getattr(bar, "openinterest", 0.0) or 0.0

    def stop(self):
        if not self._source_closed and self._source_opened:
            self._source_cursor.close()
        self._source_closed = True
        super().stop()
