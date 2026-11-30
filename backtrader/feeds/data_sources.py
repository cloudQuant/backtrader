"""Iteration 75 historical event sources and merge cursor.

Each configured source is opened once per run and yields typed events.  The
merge cursor keeps one head per source, so a global minimum is available
without materializing a whole file.  Peeking never advances a file cursor;
it only reads the already-buffered head.
"""

import csv
import gzip
import json
import math
from datetime import datetime, timezone

from .. import errors
from ..channel import EventPriority
from ..events import BarEvent, FundingEvent, OrderBookSnapshot, TickEvent
from ..utils import date2num

UTC = timezone.utc

_PRIORITY = {
    "funding": int(EventPriority.FUNDING),
    "tick": int(EventPriority.TICK),
    "orderbook": int(EventPriority.ORDERBOOK),
    "bar": int(EventPriority.BAR),
}


def _open_text(path):
    if path.endswith(".gz"):
        return gzip.open(path, mode="rt", encoding="utf-8", newline="")
    return open(path, mode="r", encoding="utf-8", newline="")


def _finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def parse_optional_float(value):
    """Parse an optional finite float; empty/missing/non-finite yields None."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number):
        return None
    return number


def parse_required_float(value):
    """Parse a finite float, raising ValueError on missing or non-finite."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite float value: %s" % (value,))
    return number


def parse_levels(value):
    """Parse orderbook levels from JSON text or a list of pairs."""
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, list):
        raise ValueError("Order book levels must be a list")
    out = []
    for pair in data:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Invalid order book level")
        try:
            out.append(
                (parse_required_float(pair[0]), parse_required_float(pair[1]))
            )
        except TypeError as exc:
            raise ValueError("Invalid order book level") from exc
    return out


def _require_columns(reader, required, path):
    if not reader.fieldnames:
        raise errors.DataError("iter75 source has no header: %s" % path)
    missing = set(required) - set(reader.fieldnames)
    if missing:
        raise errors.DataError("iter75 source missing columns %s in %s" % (sorted(missing), path))


def _rows(path, required):
    """Yield ``(lineno, mapping)`` from CSV/JSONL, validating headers."""
    is_jsonl = ".jsonl" in path
    with _open_text(path) as f:
        if is_jsonl:
            for lineno, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    yield lineno, json.loads(line)
                except json.JSONDecodeError:
                    continue
        else:
            reader = csv.DictReader(f)
            _require_columns(reader, required, path)
            for lineno, row in enumerate(reader, start=2):
                yield lineno, row


def read_ticks(path, symbol, **kwargs):
    for lineno, row in _rows(path, ("timestamp", "price", "volume", "direction")):
        try:
            ts, price, vol = float(row["timestamp"]), float(row["price"]), float(row["volume"])
            direction = row["direction"].strip().lower()
            if not all(_finite(x) for x in (ts, price, vol)) or price <= 0 or vol < 0:
                continue
            if direction not in ("buy", "sell"):
                continue
            yield ts, "tick", TickEvent(
                timestamp=ts,
                symbol=row.get("symbol") or symbol,
                exchange=row.get("exchange", ""),
                asset_type=row.get("asset_type", "spot"),
                price=price,
                volume=vol,
                direction=direction,
                trade_id=row.get("trade_id", ""),
            ), lineno
        except (ValueError, KeyError, TypeError, AttributeError):
            continue


def _parse_levels(value):
    out = parse_levels(value)
    for price, size in out:
        if price <= 0 or size < 0:
            raise ValueError("invalid orderbook level")
    return out


def read_orderbooks(path, symbol, depth=20, **kwargs):
    for lineno, row in _rows(path, ("timestamp", "bids", "asks")):
        try:
            ts = float(row["timestamp"])
            if not _finite(ts):
                continue
            yield ts, "orderbook", OrderBookSnapshot(
                timestamp=ts,
                symbol=row.get("symbol") or symbol,
                exchange=row.get("exchange", ""),
                bids=_parse_levels(row["bids"])[:depth],
                asks=_parse_levels(row["asks"])[:depth],
            ), lineno
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue


def read_funding(path, symbol, **kwargs):
    for lineno, row in _rows(path, ("timestamp", "rate")):
        try:
            ts, rate = float(row["timestamp"]), float(row["rate"])
            if not (_finite(ts) and _finite(rate)):
                continue
            yield ts, "funding", FundingEvent(
                timestamp=ts,
                symbol=row.get("symbol") or symbol,
                rate=rate,
                mark_price=float(row.get("mark_price") or 0.0),
            ), lineno
        except (ValueError, KeyError, TypeError):
            continue


def read_bars(path, symbol, **kwargs):
    for lineno, row in _rows(path, ("timestamp", "open", "high", "low", "close", "volume")):
        try:
            ts = float(row["timestamp"])
            o, h, low, c = (float(row[k]) for k in ("open", "high", "low", "close"))
            v = float(row.get("volume") or 0.0)
            oi = float(row.get("openinterest") or 0.0)
            if not all(_finite(x) for x in (ts, o, h, low, c, v, oi)):
                continue
            if v < 0 or h < max(o, c) or low > min(o, c):
                continue
            yield ts, "bar", BarEvent(
                timestamp=ts,
                symbol=row.get("symbol") or symbol,
                open=o,
                high=h,
                low=low,
                close=c,
                volume=v,
                openinterest=oi,
            ), lineno
        except (ValueError, KeyError, TypeError):
            continue


_READERS = {
    "tick": read_ticks,
    "orderbook": read_orderbooks,
    "funding": read_funding,
    "bar": read_bars,
}


class SourceCursor:
    """One file cursor holding a single head event."""

    def __init__(self, source_id, kind, path, symbol, order, options=None):
        self.source_id = source_id
        self.kind = kind
        self.path = path
        self.symbol = symbol
        self.order = order
        self.options = options or {}
        self._iterator = None
        self._head = None
        self._closed = False
        self._last_timestamp = None
        self._error = None

    def open(self):
        self._closed = False
        self._last_timestamp = None
        self._error = None
        if callable(self.path):
            factory = self.path
            produced = factory()
            self._iterator = (
                produced
                if hasattr(produced, "__next__")
                else iter(produced or ())
            )
        else:
            reader = _READERS.get(self.kind)
            if reader is None:
                raise errors.DataError("unknown iter75 source kind: %s" % self.kind)
            self._iterator = reader(self.path, self.symbol, **self.options)
        self._advance()

    def _advance(self):
        try:
            head = next(self._iterator)
        except StopIteration:
            self._head = None
            return
        timestamp, _kind, _event, lineno = head
        try:
            ordered = self._last_timestamp is None or timestamp >= self._last_timestamp
        except TypeError:
            ordered = False
        if isinstance(timestamp, (str, bytes, bool)) or not _finite(timestamp) or not ordered:
            self._head = None
            self._error = errors.DataError(
                "iter75 source %r has invalid or decreasing timestamp at row %r "
                "(previous=%r, current=%r)"
                % (self.source_id, lineno, self._last_timestamp, timestamp)
            )
            raise self._error
        self._last_timestamp = timestamp
        self._head = head

    def peek(self):
        if self._error is not None:
            raise self._error
        return self._head

    def pop(self):
        head = self.peek()
        if head is None:
            return None
        self._advance()
        return head

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._head = None
        self._iterator = None


class MergeCursor:
    """Keep one head per source; expose the globally smallest event."""

    def __init__(self, sources):
        self.sources = list(sources)

    def open(self):
        for s in self.sources:
            s.open()

    def close(self):
        for s in self.sources:
            s.close()

    @staticmethod
    def key(source, head):
        ts, kind, _event, lineno = head
        return (ts, _PRIORITY.get(kind, 99), source.order, lineno)

    def peek(self):
        best = None
        for source in self.sources:
            head = source.peek()
            if head is None:
                continue
            key = self.key(source, head)
            if best is None or key < best[0]:
                best = (key, source, head)
        return best

    def pop(self):
        best = self.peek()
        if best is None:
            return None
        _key, source, head = best
        source.pop()
        return head


def to_datetime(timestamp):
    return datetime.fromtimestamp(float(timestamp), tz=UTC)


def bar_key(timestamp):
    return date2num(to_datetime(timestamp))


class TickBarCursor:
    """Wrap a tick cursor and emit completed bars with visual-time ordering.

    Buckets are fixed UTC intervals.  A bucket is published when a later tick
    crosses its end, or at EOF when the source explicitly proves closure via
    ``end_watermark``.  A plain CSV EOF does not prove the last bucket.
    """

    def __init__(self, base, bar_seconds, end_watermark=None):
        self.base = base
        self.order = base.order
        self.symbol = base.symbol
        self.bar_seconds = int(bar_seconds)
        self.end_watermark = end_watermark
        self._builder = None
        self._ready = []

    def open(self):
        self.base.open()

    def close(self):
        self.base.close()

    def _buckets_ready(self, cutoff, available_at):
        if self._builder is None:
            return
        if self._builder["end"] <= cutoff:
            self._ready.append(
                (available_at, "bar", self._builder["event"], self._builder["line"])
            )
            self._builder = None

    def peek(self):
        head = self.base.peek()
        if head is None:
            if self._builder is not None and self.end_watermark is not None:
                if self._builder["end"] <= self.end_watermark:
                    self._buckets_ready(self.end_watermark, self._builder["end"])
            return self._ready[0] if self._ready else None
        if self._ready:
            ready = self._ready[0]
            if (ready[0], _PRIORITY["bar"]) <= (head[0], _PRIORITY.get(head[1], 99)):
                return ready
        return head

    def pop(self):
        head = self.peek()
        if head is None:
            return None
        if self._ready and head is self._ready[0]:
            return self._ready.pop(0)
        raw = self.base.pop()
        ts, kind, event, lineno = raw
        end = (int(ts) // self.bar_seconds) * self.bar_seconds + self.bar_seconds
        # The crossing tick is itself visible before it proves the previous
        # bucket complete.  The bar retains its bucket-end timestamp, but its
        # merge key is the crossing tick's availability time.
        self._buckets_ready(end - self.bar_seconds, ts)
        if self._builder is None or self._builder["end"] != end:
            self._builder = {
                "end": end,
                "start": end - self.bar_seconds,
                "open": event.price,
                "high": event.price,
                "low": event.price,
                "close": event.price,
                "volume": event.volume,
                "line": lineno,
            }
        else:
            b = self._builder
            b["high"] = max(b["high"], event.price)
            b["low"] = min(b["low"], event.price)
            b["close"] = event.price
            b["volume"] += event.volume
        self._builder["event"] = BarEvent(
            timestamp=float(end),
            symbol=event.symbol,
            open=self._builder["open"],
            high=self._builder["high"],
            low=self._builder["low"],
            close=self._builder["close"],
            volume=self._builder["volume"],
        )
        return raw
