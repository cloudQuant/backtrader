"""Lazy streaming single-file & shard-byte-range CSV feeds and LRU handle pool (Iteration 52)."""

from __future__ import annotations

import collections
import datetime
import hashlib
import math
import os
from dataclasses import dataclass
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

from ..dataseries import TimeFrame
from ..errors import DataSourceCorruptionError, DynamicModeConfigurationError
from ..feed import DataBase
from ..utils import date2num
from .dynamic_types import AssetClass, InstrumentMetadata, SourceLayout, SourceLocator


@dataclass
class FeedReadMetrics:
    """Observable counters proving zero factory/open/read work before activation (AC52-04)."""

    factory_calls: int = 0
    file_opens: int = 0
    file_closes: int = 0
    open_handles: int = 0
    peak_open_handles: int = 0
    bytes_read: int = 0
    rows_parsed: int = 0

    def record_open(self) -> None:
        """Increment open handle counter and update high-water mark."""
        self.file_opens += 1
        self.open_handles += 1
        self.peak_open_handles = max(self.peak_open_handles, self.open_handles)

    def record_close(self) -> None:
        """Decrement open handle counter on deterministic close."""
        self.file_closes += 1
        self.open_handles = max(0, self.open_handles - 1)


@dataclass(frozen=True, slots=True)
class ParsedBarRow:
    """Validated OHLCV+OI bar parsed from one streaming CSV record."""

    dt_num: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    openinterest: float


def _parse_iso_timestamp_to_num(raw_ts: str, source_desc: str) -> float:
    text = raw_ts.strip()
    if not text:
        raise DataSourceCorruptionError(f"Empty timestamp in {source_desc}")
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            d = datetime.date.fromisoformat(text)
            dt = datetime.datetime(d.year, d.month, d.day)
        else:
            candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.datetime.fromisoformat(candidate)
            if dt.tzinfo is not None and dt.utcoffset() is not None:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    except ValueError as exc:
        raise DataSourceCorruptionError(f"Malformed timestamp {raw_ts!r} in {source_desc}") from exc
    dt_num = float(date2num(dt))
    if not math.isfinite(dt_num) or dt_num <= 0.0:
        raise DataSourceCorruptionError(f"Invalid ordinal {dt_num!r} in {source_desc}")
    return dt_num


def _parse_csv_bar_line(
    raw_line: str,
    *,
    separator: str,
    source_desc: str,
) -> Tuple[Optional[ParsedBarRow], bool]:
    """Parse one CSV line into (ParsedBarRow | None, is_suspended).

    Expected columns:
    ``datetime,open,high,low,close,volume[,openinterest[,suspended]]``
    If ``suspended`` is ``1`` / ``true`` / ``halt`` / ``suspended``, returns ``(row, True)``
    together with validated timestamp checked by the caller.
    """
    stripped = raw_line.strip()
    if not stripped:
        raise DataSourceCorruptionError(f"Unexpected blank CSV data line in {source_desc}")
    tokens = stripped.split(separator)
    if len(tokens) < 6 or len(tokens) > 8:
        raise DataSourceCorruptionError(
            f"Expected 6..8 CSV columns in {source_desc}, got {len(tokens)}: {stripped[:80]!r}"
        )
    dt_num = _parse_iso_timestamp_to_num(tokens[0], source_desc)

    if len(tokens) == 8:
        susp_tok = tokens[7].strip().lower()
        if susp_tok in {"1", "true", "halt", "suspended"}:
            return (
                ParsedBarRow(dt_num, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                True,
            )
        if susp_tok not in {"0", "false", "", "normal", "trading"}:
            raise DataSourceCorruptionError(
                f"Invalid suspension flag {tokens[7]!r} in {source_desc}"
            )

    try:
        o_val = float(tokens[1])
        h_val = float(tokens[2])
        l_val = float(tokens[3])
        c_val = float(tokens[4])
        v_val = float(tokens[5])
        oi_val = float(tokens[6]) if len(tokens) >= 7 and tokens[6].strip() else 0.0
    except ValueError as exc:
        raise DataSourceCorruptionError(
            f"Non-numeric OHLCV field in {source_desc}: {stripped[:80]!r}"
        ) from exc

    for fname, val in (
        ("open", o_val),
        ("high", h_val),
        ("low", l_val),
        ("close", c_val),
        ("volume", v_val),
        ("openinterest", oi_val),
    ):
        if not math.isfinite(val):
            raise DataSourceCorruptionError(f"Non-finite {fname}={val!r} in {source_desc}")

    if o_val < 0.0 or h_val < 0.0 or l_val < 0.0 or c_val < 0.0 or v_val < 0.0:
        raise DataSourceCorruptionError(f"Negative price or volume in {source_desc}")
    if h_val + 1e-12 < l_val or o_val > h_val + 1e-12 or o_val + 1e-12 < l_val:
        raise DataSourceCorruptionError(f"Inconsistent OHLC bounds in {source_desc}")
    if c_val > h_val + 1e-12 or c_val + 1e-12 < l_val:
        raise DataSourceCorruptionError(f"Close outside [low, high] in {source_desc}")

    return ParsedBarRow(dt_num, o_val, h_val, l_val, c_val, v_val, oi_val), False


class ShardHandlePool:
    """Bounded LRU binary file handle pool (default max_open_handles=64) for sharded feeds."""

    def __init__(
        self,
        *,
        max_open_handles: int = 64,
        block_bytes: int = 65536,
        metrics: Optional[FeedReadMetrics] = None,
    ) -> None:
        if max_open_handles < 1 or max_open_handles > 64:
            raise ValueError("ShardHandlePool.max_open_handles must be in [1, 64]")
        if block_bytes < 512 or block_bytes > 1024 * 1024:
            raise ValueError("ShardHandlePool.block_bytes must be in [512, 1 MiB]")
        self.max_open_handles = max_open_handles
        self.block_bytes = block_bytes
        self.metrics = metrics if metrics is not None else FeedReadMetrics()
        self._handles: collections.OrderedDict[str, Tuple[BinaryIO, int]] = (
            collections.OrderedDict()
        )

    @property
    def open_handle_count(self) -> int:
        """Current number of open pooled shard descriptors."""
        return len(self._handles)

    def _acquire(self, path: str) -> Tuple[BinaryIO, int]:
        cached = self._handles.get(path)
        if cached is not None:
            self._handles.move_to_end(path)
            return cached
        while len(self._handles) >= self.max_open_handles:
            _old_path, (old_fh, _sz) = self._handles.popitem(last=False)
            try:
                old_fh.close()
            finally:
                self.metrics.record_close()
        try:
            # pylint: disable=consider-using-with
            fh = open(path, "rb")
        except OSError as exc:
            raise DataSourceCorruptionError(f"Cannot open shard file {path!r}: {exc}") from exc
        self.metrics.record_open()
        try:
            fh.seek(0, os.SEEK_END)
            size = int(fh.tell())
        except OSError as exc:
            fh.close()
            self.metrics.record_close()
            raise DataSourceCorruptionError(f"Cannot stat shard file {path!r}: {exc}") from exc
        self._handles[path] = (fh, size)
        return fh, size

    def validate_byte_range(self, path: str, byte_start: int, byte_end: int) -> int:
        """Verify [byte_start, byte_end) lies on exact newline record boundaries."""
        fh, file_size = self._acquire(path)
        actual_end = file_size if byte_end < 0 else byte_end
        if byte_start < 0 or actual_end < byte_start or actual_end > file_size:
            raise DataSourceCorruptionError(
                f"Shard byte range [{byte_start}, {actual_end}) out of file bounds "
                f"(size={file_size}) for {path!r}"
            )
        if byte_start > 0:
            fh.seek(byte_start - 1)
            prev_b = fh.read(1)
            self.metrics.bytes_read += len(prev_b)
            if prev_b != b"\n":
                raise DataSourceCorruptionError(
                    f"Shard byte_start={byte_start} is misaligned "
                    f"(preceding byte {prev_b!r} != LF) in {path!r}"
                )
        if byte_start < actual_end < file_size:
            fh.seek(actual_end - 1)
            end_b = fh.read(1)
            self.metrics.bytes_read += len(end_b)
            if end_b != b"\n":
                raise DataSourceCorruptionError(
                    f"Shard byte_end={actual_end} is misaligned (terminal byte {end_b!r} != LF) "
                    f"in {path!r}"
                )
        return actual_end

    def read_chunk(self, path: str, offset: int, max_bytes: int) -> bytes:
        """Read up to max_bytes starting at offset from the pooled binary handle."""
        if max_bytes <= 0:
            return b""
        fh, _size = self._acquire(path)
        fh.seek(offset)
        chunk = fh.read(min(max_bytes, self.block_bytes))
        self.metrics.bytes_read += len(chunk)
        return chunk

    def close_all(self) -> None:
        """Deterministically close all pooled binary file handles."""
        while self._handles:
            _path, (fh, _sz) = self._handles.popitem(last=False)
            try:
                fh.close()
            finally:
                self.metrics.record_close()


class _StreamingManagedCSVBase(DataBase):  # pylint: disable=too-many-instance-attributes
    """Base class for lazy single-file and sharded dynamic CSV feeds with 1-bar lookahead."""

    params = (
        ("headers", True),
        ("separator", ","),
    )

    def __init__(
        self,
        *args: Any,
        instrument_meta: InstrumentMetadata,
        metrics: FeedReadMetrics,
        **kwargs: Any,
    ) -> None:
        if kwargs.get("filters"):
            raise DynamicModeConfigurationError(
                "Stateful feed filters are not supported on dynamic managed feeds"
            )
        kwargs.setdefault("name", instrument_meta.instrument_id)
        super().__init__(*args, **kwargs)
        self.instrument_id: str = instrument_meta.instrument_id
        self.asset_class: str = AssetClass(instrument_meta.asset_class).value
        self.instrument_meta: InstrumentMetadata = instrument_meta
        self._metrics: FeedReadMetrics = metrics
        self._peeked_bar: Optional[ParsedBarRow] = None
        self._last_parsed_dt: Optional[float] = None
        self.last_bar_dt: Optional[float] = None
        self.last_close_price: float = float("nan")
        self.has_fresh_bar_at_step: bool = False
        self.source_eof: bool = False
        self.source_state: str = "REGISTERED"
        self.last_suspended_dt: Optional[float] = None
        self.archived_at: Optional[float] = None
        self.archived_reason: str = ""
        self._is_managed_dynamic_data: bool = True

    def _source_description(self) -> str:
        return f"{self.instrument_id}({self.p.dataname})"

    def _read_next_raw_line(self) -> Optional[str]:
        raise NotImplementedError

    def _close_underlying_handle(self) -> None:
        """Release any owned file descriptor or byte buffer."""

    def _release_subclass_buffers(self) -> None:
        super()._release_subclass_buffers()
        self._peeked_bar = None
        self._close_underlying_handle()

    def _ensure_peeked_bar(self) -> Optional[ParsedBarRow]:
        if self._peeked_bar is not None:
            return self._peeked_bar
        if self.source_eof:
            return None

        sep = str(self.p.separator)
        desc = self._source_description()
        while True:
            raw_line = self._read_next_raw_line()
            if raw_line is None:
                self.source_eof = True
                self.source_state = "EOF"
                self._close_underlying_handle()
                return None

            parsed, is_suspended = _parse_csv_bar_line(raw_line, separator=sep, source_desc=desc)
            assert parsed is not None
            if self._last_parsed_dt is not None:
                if abs(parsed.dt_num - self._last_parsed_dt) <= 1e-12:
                    raise DataSourceCorruptionError(
                        f"Duplicate bar timestamp {parsed.dt_num:.8f} in {desc}"
                    )
                if parsed.dt_num < self._last_parsed_dt:
                    raise DataSourceCorruptionError(
                        f"Out-of-order bar timestamp {parsed.dt_num:.8f} < "
                        f"{self._last_parsed_dt:.8f} in {desc}"
                    )
            self._last_parsed_dt = parsed.dt_num
            self._metrics.rows_parsed += 1

            if is_suspended:
                self.source_state = "SUSPENDED"
                self.last_suspended_dt = parsed.dt_num
                continue

            self._peeked_bar = parsed
            return parsed

    def peek_next_dt(self) -> Optional[float]:
        """Return the timestamp of the next unconsumed bar without advancing lines."""
        row = self._ensure_peeked_bar()
        return None if row is None else row.dt_num

    def _load(self) -> bool:
        row = self._ensure_peeked_bar()
        if row is None:
            self.has_fresh_bar_at_step = False
            return False
        self._peeked_bar = None
        lines: Any = self.lines
        lines.datetime[0] = row.dt_num
        lines.open[0] = row.open
        lines.high[0] = row.high
        lines.low[0] = row.low
        lines.close[0] = row.close
        lines.volume[0] = row.volume
        lines.openinterest[0] = row.openinterest
        self.last_bar_dt = row.dt_num
        self.last_close_price = row.close
        self.has_fresh_bar_at_step = True
        self.source_state = "ACTIVE_BAR"
        return True

    def stop(self) -> None:
        super().stop()
        self._peeked_bar = None
        self._close_underlying_handle()


class StreamingSingleFileCSVData(_StreamingManagedCSVBase):
    """Streaming one-file-per-instrument CSV feed opened strictly at start()."""

    def __init__(
        self,
        *args: Any,
        instrument_meta: InstrumentMetadata,
        metrics: FeedReadMetrics,
        **kwargs: Any,
    ) -> None:
        self._fh: Optional[BinaryIO] = None
        super().__init__(*args, instrument_meta=instrument_meta, metrics=metrics, **kwargs)

    def start(self) -> None:
        super().start()
        if self._fh is None:
            path = str(self.p.dataname)
            try:
                # pylint: disable=consider-using-with
                self._fh = open(path, "rb")
            except OSError as exc:
                raise DataSourceCorruptionError(
                    f"Cannot open dynamic single-file source {path!r}: {exc}"
                ) from exc
            self._metrics.record_open()
        self.source_eof = False
        self.source_state = "OPEN"
        if bool(self.p.headers):
            header = self._fh.readline()
            self._metrics.bytes_read += len(header)
            if not header:
                self.source_eof = True
                self.source_state = "EOF"
                self._close_underlying_handle()

    def _read_next_raw_line(self) -> Optional[str]:
        if self._fh is None:
            return None
        raw = self._fh.readline()
        if not raw:
            return None
        self._metrics.bytes_read += len(raw)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DataSourceCorruptionError(
                f"Invalid UTF-8 bytes in {self._source_description()}"
            ) from exc

    def _close_underlying_handle(self) -> None:
        if self._fh is not None:
            fh = self._fh
            self._fh = None
            try:
                fh.close()
            finally:
                self._metrics.record_close()


class StreamingShardByteRangeCSVData(_StreamingManagedCSVBase):
    """Streaming shard [byte_start, byte_end) CSV feed backed by bounded ShardHandlePool."""

    def __init__(
        self,
        *args: Any,
        instrument_meta: InstrumentMetadata,
        locator: SourceLocator,
        pool: ShardHandlePool,
        metrics: FeedReadMetrics,
        **kwargs: Any,
    ) -> None:
        self._locator = locator
        self._pool = pool
        self._cursor_offset: int = locator.byte_start
        self._resolved_end: int = locator.byte_end
        self._line_buf: bytearray = bytearray()
        self._active_cursor: bool = False
        kwargs.setdefault("dataname", locator.path)
        kwargs["headers"] = locator.has_header
        super().__init__(*args, instrument_meta=instrument_meta, metrics=metrics, **kwargs)

    def start(self) -> None:
        super().start()
        self._resolved_end = self._pool.validate_byte_range(
            self._locator.path, self._locator.byte_start, self._locator.byte_end
        )
        self._cursor_offset = self._locator.byte_start
        self._line_buf.clear()
        self._active_cursor = True
        self.source_eof = False
        self.source_state = "OPEN"
        if self._locator.has_header:
            hdr = self._read_next_raw_line()
            if hdr is None:
                self.source_eof = True
                self.source_state = "EOF"
                self._close_underlying_handle()

    def _read_next_raw_line(self) -> Optional[str]:
        if not self._active_cursor:
            return None
        while True:
            nl_pos = self._line_buf.find(b"\n")
            if nl_pos != -1:
                raw_bytes = bytes(self._line_buf[: nl_pos + 1])
                del self._line_buf[: nl_pos + 1]
                try:
                    return raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise DataSourceCorruptionError(
                        f"Invalid UTF-8 bytes in {self._source_description()}"
                    ) from exc

            remaining = self._resolved_end - self._cursor_offset
            if remaining <= 0:
                if self._line_buf:
                    raw_bytes = bytes(self._line_buf)
                    self._line_buf.clear()
                    try:
                        return raw_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise DataSourceCorruptionError(
                            f"Invalid UTF-8 tail in {self._source_description()}"
                        ) from exc
                return None

            chunk = self._pool.read_chunk(self._locator.path, self._cursor_offset, remaining)
            if not chunk:
                raise DataSourceCorruptionError(
                    f"Unexpected truncated shard read at offset {self._cursor_offset} "
                    f"before byte_end={self._resolved_end} in {self._source_description()}"
                )
            self._cursor_offset += len(chunk)
            self._line_buf.extend(chunk)

    def _close_underlying_handle(self) -> None:
        self._line_buf.clear()
        self._active_cursor = False


class StreamingCSVFeedFactory:
    """Lazy feed factory supporting SINGLE_FILE and SHARD_BYTE_RANGE with deterministic cleanup."""

    def __init__(
        self,
        *,
        timeframe: int = TimeFrame.Days,
        compression: int = 1,
        max_open_shard_handles: int = 64,
        shard_block_bytes: int = 65536,
        separator: str = ",",
    ) -> None:
        self.timeframe = timeframe
        self.compression = compression
        self.separator = separator
        self.metrics = FeedReadMetrics()
        self.shard_pool = ShardHandlePool(
            max_open_handles=max_open_shard_handles,
            block_bytes=shard_block_bytes,
            metrics=self.metrics,
        )
        self._live_feeds: Dict[int, _StreamingManagedCSVBase] = {}

    def __call__(self, meta: InstrumentMetadata) -> _StreamingManagedCSVBase:
        self.metrics.factory_calls += 1
        if meta.source is None:
            raise DataSourceCorruptionError(
                f"Instrument {meta.instrument_id!r} has no SourceLocator configured"
            )
        loc = meta.source
        feed: _StreamingManagedCSVBase
        if loc.layout == SourceLayout.SINGLE_FILE:
            feed = StreamingSingleFileCSVData(
                dataname=loc.path,
                headers=loc.has_header,
                separator=self.separator,
                timeframe=self.timeframe,
                compression=self.compression,
                instrument_meta=meta,
                metrics=self.metrics,
            )
        elif loc.layout == SourceLayout.SHARD_BYTE_RANGE:
            feed = StreamingShardByteRangeCSVData(
                locator=loc,
                pool=self.shard_pool,
                separator=self.separator,
                timeframe=self.timeframe,
                compression=self.compression,
                instrument_meta=meta,
                metrics=self.metrics,
            )
        else:
            raise DynamicModeConfigurationError(
                f"Unsupported SourceLayout {loc.layout!r} for StreamingCSVFeedFactory"
            )
        self._live_feeds[id(feed)] = feed
        return feed

    def release_feed(self, feed: Any) -> None:
        """Stop and deregister a single managed feed."""
        self._live_feeds.pop(id(feed), None)
        stop_fn = getattr(feed, "stop", None)
        if callable(stop_fn):
            stop_fn()

    def close_all(self) -> None:
        """Deterministically close all active feeds and pooled shard descriptors."""
        feeds: List[_StreamingManagedCSVBase] = list(self._live_feeds.values())
        self._live_feeds.clear()
        first_err: Optional[BaseException] = None
        for feed in feeds:
            try:
                feed.stop()
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                if first_err is None:
                    first_err = exc
        try:
            self.shard_pool.close_all()
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            if first_err is None:
                first_err = exc
        if first_err is not None:
            raise first_err


def compute_file_sha256(path: str) -> str:
    """Compute streaming SHA-256 hex digest of an on-disk file in 64 KiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(65536)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()
