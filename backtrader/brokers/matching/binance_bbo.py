"""Binance BBO/depth data loading for HFT backtesting.

Parses Binance best-bid/offer and depth/trade dumps (CSV/JSON/zip) into the
event format consumed by the tick-level matching engine, optionally bridging to
``hftbacktest``'s ``FuseMarketDepth`` when available.
"""

from __future__ import annotations

import bisect
import csv
import io
import json
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Iterator, Optional

import numpy as np

from ...utils.log_message import get_logger

logger = get_logger(__name__)

try:
    from hftbacktest import FuseMarketDepth
except Exception:
    logger.warning("binance_bbo:24 fallback on Exception")
    FuseMarketDepth = None

EXCH_EVENT = 1 << 31
LOCAL_EVENT = 1 << 30
BUY_EVENT = 1 << 29
SELL_EVENT = 1 << 28
DEPTH_EVENT = 1
TRADE_EVENT = 2
DEPTH_BBO_EVENT = 5

EVENT_DTYPE = np.dtype(
    [
        ("ev", "u8"),
        ("exch_ts", "i8"),
        ("local_ts", "i8"),
        ("px", "f8"),
        ("qty", "f8"),
        ("order_id", "u8"),
        ("ival", "i8"),
        ("fval", "f8"),
    ],
    align=True,
)

_LATENCY_DTYPE = np.dtype(
    [("req_ts", "i8"), ("exch_ts", "i8"), ("resp_ts", "i8"), ("_padding", "i8")],
    align=True,
)

_FILENAME_RE = re.compile(
    r"^(?P<symbol>[A-Z0-9]+)-(?P<kind>[A-Za-z]+)-(?P<date>\d{4}-\d{2}-\d{2})\.zip$"
)


@dataclass(frozen=True)
class BinanceBBOConversionResult:
    """Result of converting a Binance BBO + trades zip pair.

    Attributes:
        symbol: Native exchange symbol extracted from the input zip
            filename (for example ``"BTCUSDT"``).
        bt_symbol: Backtrader-style symbol used for the generated tick
            CSV and order-book JSONL files. Defaults to the
            :func:`_default_bt_symbol` mapping if the caller did not
            pass an explicit value.
        date: ISO-style date (``YYYY-MM-DD``) parsed from the input zip
            filename.
        hft_npz_path: Path of the consolidated ``.npz`` file containing
            the unified feed stream that downstream HFT tooling
            (latency generators, matching engine) consumes.
        backtrader_ticks_path: Path of the generated Backtrader tick
            CSV file.
        backtrader_orderbook_path: Path of the generated Backtrader
            order-book JSONL file.
        base_event_count: Number of raw feed events read from the input
            zip files before the ``start_ms`` / ``end_ms`` window was
            applied.
        final_event_count: Number of events written to ``hft_npz_path``
            after windowing, deduplication and book/trade merging.
        book_rows: Number of best-bid/best-ask rows actually written to
            ``backtrader_orderbook_path``.
        trade_rows: Number of trade rows actually written to
            ``backtrader_ticks_path``.
    """

    symbol: str
    bt_symbol: str
    date: str
    hft_npz_path: Path
    backtrader_ticks_path: Path
    backtrader_orderbook_path: Path
    base_event_count: int
    final_event_count: int
    book_rows: int
    trade_rows: int


@dataclass(frozen=True)
class BinanceBBOLatencyResult:
    """Result of :func:`generate_latency_from_hft_events`.

    Attributes:
        latency_npz_path: Path of the ``.npz`` file containing the
            synthesised latency record. The file holds a single
            ``data`` array with the dtype defined by
            ``_LATENCY_DTYPE``.
        row_count: Number of latency rows actually written to
            ``latency_npz_path`` — i.e. the number of dual-marked feed
            events that were turned into latency records.
    """

    latency_npz_path: Path
    row_count: int


@dataclass(frozen=True)
class _BookRow:
    exch_ms: int
    local_ms: int
    bid_price: float
    bid_qty: float
    ask_price: float
    ask_qty: float


def convert_binance_bbo_zip_pair(
    book_ticker_zip_path,
    trades_zip_path,
    output_directory,
    bt_symbol: Optional[str] = None,
    exchange: str = "binance",
    asset_type: str = "futures",
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
    max_book_rows: Optional[int] = None,
    max_trade_rows: Optional[int] = None,
    tick_size: float = 0.01,
    lot_size: float = 0.001,
    latency_policy: str = "require_causal_sample",
) -> BinanceBBOConversionResult:
    """Convert a BBO/trades pair, publishing output only after success.

    The archives do not contain measured local trade receive times. Trade
    timestamps in the result are simulated using only book delay samples
    whose event-time proxy has already arrived by the trade exchange time.
    By default a trade without such a sample fails conversion. Explicit
    ``simulation_zero_before_first`` keeps that trade with a zero-delay
    *simulation*, marked as unknown rather than measured. CSV columns and
    NPZ timing arrays preserve the per-trade provenance of these proxies.
    """
    if latency_policy not in {"require_causal_sample", "simulation_zero_before_first"}:
        raise ValueError(f"unsupported latency_policy: {latency_policy}")
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bbo-convert-", dir=output_directory) as tmp:
        result = _convert_binance_bbo_zip_pair(
            book_ticker_zip_path,
            trades_zip_path,
            tmp,
            bt_symbol=bt_symbol,
            exchange=exchange,
            asset_type=asset_type,
            start_ms=start_ms,
            end_ms=end_ms,
            max_book_rows=max_book_rows,
            max_trade_rows=max_trade_rows,
            tick_size=tick_size,
            lot_size=lot_size,
            latency_policy=latency_policy,
        )
        updates = {}
        for name in ("hft_npz_path", "backtrader_ticks_path", "backtrader_orderbook_path"):
            source = getattr(result, name)
            target = output_directory / source.name
            os.replace(source, target)
            updates[name] = target
        return replace(result, **updates)


def _convert_binance_bbo_zip_pair(
    book_ticker_zip_path,
    trades_zip_path,
    output_directory,
    bt_symbol: Optional[str] = None,
    exchange: str = "binance",
    asset_type: str = "futures",
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
    max_book_rows: Optional[int] = None,
    max_trade_rows: Optional[int] = None,
    tick_size: float = 0.01,
    lot_size: float = 0.001,
    latency_policy: str = "require_causal_sample",
) -> BinanceBBOConversionResult:
    """Convert a Binance ``bookTicker`` + trades zip pair into HFT-ready artifacts.

    The function reads the two zip archives produced by Binance's
    public data export, applies an optional time window, and emits
    three files inside ``output_directory``:

    * a Backtrader-friendly tick CSV (``backtrader_ticks_path``),
    * a Backtrader-friendly best-bid/ask JSONL stream
      (``backtrader_orderbook_path``),
    * a consolidated ``.npz`` file (``hft_npz_path``) used by the rest
      of the HFT stack (latency synthesis, matching engine playback,
      branch comparison).

    Args:
        book_ticker_zip_path: Path of the ``bookTicker`` zip archive
            exported by Binance. The filename must match the
            ``<SYMBOL>-bookTicker-<DATE>.zip`` convention enforced by
            ``_SYMBOL_DATE_RE``.
        trades_zip_path: Path of the matching ``trades`` zip archive.
            Must share both the symbol and date of
            ``book_ticker_zip_path``.
        output_directory: Destination directory. Created with
            ``parents=True`` if it does not already exist.
        bt_symbol: Backtrader-style symbol written to the output files.
            When ``None`` (the default) it is derived from ``symbol``
            via :func:`_default_bt_symbol`.
        exchange: Exchange tag written into the tick CSV.
        asset_type: Asset-class tag written into the tick CSV
            (``"futures"``, ``"spot"`` ...).
        start_ms: Optional inclusive lower bound (epoch ms) for the
            events to keep. ``None`` keeps everything from the start of
            the archive.
        end_ms: Optional inclusive upper bound (epoch ms) for the events
            to keep. ``None`` keeps everything until the end of the
            archive.
        max_book_rows: Optional cap on the number of book rows written
            to the order-book JSONL file (useful for tests).
        max_trade_rows: Optional cap on the number of trade rows written
            to the tick CSV (useful for tests).
        tick_size: Minimum price increment for the symbol. Currently
            informational — written into the consolidated ``.npz``
            metadata so downstream consumers can use it.
        lot_size: Minimum quantity increment for the symbol. Currently
            informational — written into the consolidated ``.npz``
            metadata so downstream consumers can use it.

    Returns:
        BinanceBBOConversionResult: Paths of every artifact that was
        written together with the row/event counts for quick
        verification.

    Raises:
        ValueError: If ``book_ticker_zip_path`` and ``trades_zip_path``
            do not share the same symbol and date.
    """
    book_ticker_zip_path = Path(book_ticker_zip_path)
    trades_zip_path = Path(trades_zip_path)
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)

    symbol, date = _extract_symbol_and_date(book_ticker_zip_path)
    trade_symbol, trade_date = _extract_symbol_and_date(trades_zip_path)
    if trade_symbol != symbol or trade_date != date:
        raise ValueError("bookTicker and trades zip files must have the same symbol and date")

    bt_symbol = bt_symbol or _default_bt_symbol(symbol)

    ticks_path = output_directory / f"tick_{symbol}_{date.replace('-', '')}.csv"
    orderbook_path = output_directory / f"orderbook_{symbol}_{date.replace('-', '')}.jsonl"
    hft_npz_path = output_directory / f"{symbol}_{date.replace('-', '')}.npz"

    depth_events = []
    trade_events = []
    book_rows = []
    trade_timing = []

    with (
        ticks_path.open("w", encoding="utf-8", newline="") as tick_file,
        orderbook_path.open("w", encoding="utf-8") as orderbook_file,
    ):
        tick_writer = csv.DictWriter(
            tick_file,
            fieldnames=[
                "timestamp",
                "symbol",
                "exchange",
                "asset_type",
                "price",
                "volume",
                "direction",
                "trade_id",
                "exchange_timestamp",
                "latency_provenance",
                "latency_reference_timestamp",
                "bid_price",
                "ask_price",
                "bid_volume",
                "ask_volume",
            ],
        )
        tick_writer.writeheader()

        for row in _iter_book_ticker_rows(book_ticker_zip_path):
            exch_ms = row["transaction_time"]
            if not _in_window(exch_ms, start_ms, end_ms):
                continue
            local_ms = max(row["event_time"], exch_ms)
            book_row = _BookRow(
                exch_ms=exch_ms,
                local_ms=local_ms,
                bid_price=row["best_bid_price"],
                bid_qty=row["best_bid_qty"],
                ask_price=row["best_ask_price"],
                ask_qty=row["best_ask_qty"],
            )
            book_rows.append(book_row)
            depth_events.append(
                (
                    DEPTH_BBO_EVENT | SELL_EVENT,
                    exch_ms * 1_000_000,
                    local_ms * 1_000_000,
                    book_row.ask_price,
                    book_row.ask_qty,
                    0,
                    0,
                    0.0,
                )
            )
            depth_events.append(
                (
                    DEPTH_BBO_EVENT | BUY_EVENT,
                    exch_ms * 1_000_000,
                    local_ms * 1_000_000,
                    book_row.bid_price,
                    book_row.bid_qty,
                    0,
                    0,
                    0.0,
                )
            )
            if max_book_rows is not None and len(book_rows) >= max_book_rows:
                break

        if not book_rows:
            raise ValueError("No bookTicker rows matched the selected window")

        book_rows.sort(key=lambda row: (row.local_ms, row.exch_ms))
        for book_row in book_rows:
            orderbook_file.write(
                json.dumps(
                    {
                        "timestamp": book_row.local_ms / 1000.0,
                        "timestamp_provenance": "exchange_event_time_proxy_not_receive",
                        "symbol": bt_symbol,
                        "exchange": exchange,
                        "asset_type": asset_type,
                        "bids": [[book_row.bid_price, book_row.bid_qty]],
                        "asks": [[book_row.ask_price, book_row.ask_qty]],
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )

        book_event_times = [row.local_ms for row in book_rows]
        latency_lookup_ms = [row.local_ms - row.exch_ms for row in book_rows]

        prepared_trades = []
        for row in _iter_trades_rows(trades_zip_path):
            exch_ms = row["time"]
            if not _in_window(exch_ms, start_ms, end_ms):
                continue
            latency_ms = _lookup_latency_ms(exch_ms, book_event_times, latency_lookup_ms)
            if latency_ms is None:
                if latency_policy != "simulation_zero_before_first":
                    raise ValueError(
                        "No causally available historical latency sample for a trade; "
                        "supply a suitable source or explicitly choose "
                        "latency_policy='simulation_zero_before_first'"
                    )
                latency_ms = 0
                reference_ms = None
                provenance = "unknown_zero_simulation"
            else:
                reference_ms = book_event_times[bisect.bisect_right(book_event_times, exch_ms) - 1]
                provenance = "causal_historical_estimate"
            local_ms = exch_ms + latency_ms
            prepared_trades.append(
                (local_ms, exch_ms, len(prepared_trades), row, provenance, reference_ms)
            )
            if max_trade_rows is not None and len(prepared_trades) >= max_trade_rows:
                break

        # The input may be unsorted and the modeled delay can reorder rows.
        # CSV order follows the same simulated arrival clock used for quotes.
        prepared_trades.sort(key=lambda item: (item[0], item[1], item[2]))
        for local_ms, exch_ms, _, row, provenance, reference_ms in prepared_trades:
            side = "sell" if row["is_buyer_maker"] else "buy"
            trade_flag = SELL_EVENT if side == "sell" else BUY_EVENT
            book_row = _lookup_book_row(local_ms, book_event_times, book_rows)
            tick_writer.writerow(
                {
                    "timestamp": f"{local_ms / 1000.0:.6f}",
                    "symbol": bt_symbol,
                    "exchange": exchange,
                    "asset_type": asset_type,
                    "price": _format_decimal(row["price"]),
                    "volume": _format_decimal(row["qty"]),
                    "direction": side,
                    "trade_id": row["id"],
                    "exchange_timestamp": f"{exch_ms / 1000.0:.6f}",
                    "latency_provenance": provenance,
                    "latency_reference_timestamp": (
                        "" if reference_ms is None else f"{reference_ms / 1000.0:.6f}"
                    ),
                    "bid_price": _format_decimal(book_row.bid_price) if book_row else "",
                    "ask_price": _format_decimal(book_row.ask_price) if book_row else "",
                    "bid_volume": _format_decimal(book_row.bid_qty) if book_row else "",
                    "ask_volume": _format_decimal(book_row.ask_qty) if book_row else "",
                }
            )
            trade_events.append(
                (
                    TRADE_EVENT | trade_flag,
                    exch_ms * 1_000_000,
                    local_ms * 1_000_000,
                    row["price"],
                    row["qty"],
                    0,
                    0,
                    0.0,
                )
            )
            trade_timing.append(
                (
                    str(row["id"]),
                    exch_ms,
                    local_ms,
                    provenance,
                    -1 if reference_ms is None else reference_ms,
                )
            )

        trade_rows = len(prepared_trades)

    depth_events.sort(key=lambda row: (row[2], row[1]))
    depth_array = np.array(depth_events, dtype=EVENT_DTYPE)
    trade_array = np.array(trade_events, dtype=EVENT_DTYPE)
    fused_depth_array = _fuse_depth_events(depth_array, tick_size=tick_size, lot_size=lot_size)
    base_array = np.empty(len(trade_array) + len(fused_depth_array), dtype=EVENT_DTYPE)
    if len(trade_array) > 0:
        base_array[: len(trade_array)] = trade_array
    if len(fused_depth_array) > 0:
        base_array[len(trade_array) :] = fused_depth_array
    base_array = _correct_local_timestamp(base_array)
    data = _correct_event_order(base_array)
    np.savez_compressed(
        hft_npz_path,
        data=data,
        timing_contract="simulated_trade_local_time_v1",
        book_local_time_provenance="exchange_event_time_proxy_not_receive",
        trade_ids=np.asarray([row[0] for row in trade_timing], dtype=str),
        trade_exchange_ms=np.asarray([row[1] for row in trade_timing], dtype="i8"),
        trade_simulated_local_ms=np.asarray([row[2] for row in trade_timing], dtype="i8"),
        trade_latency_provenance=np.asarray([row[3] for row in trade_timing], dtype=str),
        trade_latency_reference_local_ms=np.asarray([row[4] for row in trade_timing], dtype="i8"),
    )

    return BinanceBBOConversionResult(
        symbol=symbol,
        bt_symbol=bt_symbol,
        date=date,
        hft_npz_path=hft_npz_path,
        backtrader_ticks_path=ticks_path,
        backtrader_orderbook_path=orderbook_path,
        base_event_count=len(base_array),
        final_event_count=len(data),
        book_rows=len(book_rows),
        trade_rows=trade_rows,
    )


def generate_latency_from_hft_events(
    hft_npz_path,
    output_path,
    mul_entry: float = 4.0,
    offset_entry_ns: int = 0,
    mul_resp: float = 3.0,
    offset_resp_ns: int = 0,
) -> BinanceBBOLatencyResult:
    """Synthesize a latency record from the dual-marked events of an HFT feed.

    Feed timestamps from :func:`convert_binance_bbo_zip_pair` are simulated
    proxies, not measured local receive timestamps. The resulting latency
    archive carries their ``source_timing_contract`` for downstream consumers.

    Only feed events that carry both the ``EXCH_EVENT`` and ``LOCAL_EVENT``
    bits are considered (these are the rows that carry both the local
    receive timestamp and the upstream exchange timestamp). For each such
    row the function produces a latency tuple of
    ``(req_ts, exch_ts, resp_ts, reserved)`` where:

    * ``req_ts`` is the local timestamp at which the strategy requested
      the action,
    * ``exch_ts`` is the exchange-side arrival timestamp computed as
      ``local_ts + feed_latency * mul_entry + offset_entry_ns``,
    * ``resp_ts`` is the response-side arrival timestamp computed as
      ``exch_ts + feed_latency * mul_resp + offset_resp_ns``.

    The numpy scalars in the input file are converted to ``int`` so the
    output array has fixed-width integer fields.

    Args:
        hft_npz_path: Path of the HFT ``.npz`` produced by
            :func:`convert_binance_bbo_zip_pair`. The function looks for
            the ``"data"`` array inside the archive.
        output_path: Path of the latency ``.npz`` file to write. The
            parent directory is created with ``parents=True`` if it does
            not already exist. The file is written via
            ``np.savez_compressed`` and stores a single ``"data"`` array
            using ``_LATENCY_DTYPE``.
        mul_entry: Multiplier applied to the observed feed latency when
            computing ``exch_ts``. Defaults to ``4.0``.
        offset_entry_ns: Constant offset (ns) added to the entry
            latency. Useful to inject a synthetic jitter or align the
            latency trace against a benchmark. Defaults to ``0``.
        mul_resp: Multiplier applied to the observed feed latency when
            computing ``resp_ts``. Defaults to ``3.0``.
        offset_resp_ns: Constant offset (ns) added to the response
            latency. Defaults to ``0``.

    Returns:
        BinanceBBOLatencyResult: Path of the latency file and the
        number of rows written.

    Raises:
        ValueError: If the input ``.npz`` does not contain any
            dual-marked feed events.
    """
    hft_npz_path = Path(hft_npz_path)
    output_path = Path(output_path)
    with np.load(hft_npz_path) as payload:
        data = payload["data"]
        source_timing_contract = (
            str(payload["timing_contract"].item())
            if "timing_contract" in payload
            else "legacy_unspecified"
        )
    mask = (data["ev"] & EXCH_EVENT == EXCH_EVENT) & (data["ev"] & LOCAL_EVENT == LOCAL_EVENT)
    rows = data[mask]
    if len(rows) == 0:
        raise ValueError("No dual-marked feed events available for latency generation")

    order_latency = np.zeros(
        len(rows),
        dtype=_LATENCY_DTYPE,
    )
    for index, row in enumerate(rows):
        feed_latency = max(int(row["local_ts"] - row["exch_ts"]), 0)
        entry_latency = int(feed_latency * mul_entry) + int(offset_entry_ns)
        resp_latency = int(feed_latency * mul_resp) + int(offset_resp_ns)
        req_ts = int(row["local_ts"])
        exch_ts = req_ts + entry_latency
        resp_ts = exch_ts + resp_latency
        order_latency[index] = (req_ts, exch_ts, resp_ts, 0)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        output_path, data=order_latency, source_timing_contract=source_timing_contract
    )
    return BinanceBBOLatencyResult(latency_npz_path=output_path, row_count=len(order_latency))


def _iter_book_ticker_rows(zip_path: Path) -> Iterator[dict]:
    for row in _iter_zip_csv_rows(zip_path):
        yield {
            "transaction_time": int(row["transaction_time"]),
            "event_time": int(row["event_time"]),
            "best_bid_price": float(row["best_bid_price"]),
            "best_bid_qty": float(row["best_bid_qty"]),
            "best_ask_price": float(row["best_ask_price"]),
            "best_ask_qty": float(row["best_ask_qty"]),
        }


def _iter_trades_rows(zip_path: Path) -> Iterator[dict]:
    for row in _iter_zip_csv_rows(zip_path):
        yield {
            "id": row["id"],
            "price": float(row["price"]),
            "qty": float(row["qty"]),
            "time": int(row["time"]),
            "is_buyer_maker": row["is_buyer_maker"].strip().lower() == "true",
        }


def _iter_zip_csv_rows(zip_path: Path) -> Iterable[dict]:
    with zipfile.ZipFile(zip_path) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"Expected exactly one CSV entry in {zip_path}")
        with archive.open(names[0], "r") as raw:
            text_stream = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.DictReader(text_stream)
            for row in reader:
                yield row


def _extract_symbol_and_date(zip_path: Path) -> tuple[str, str]:
    match = _FILENAME_RE.match(zip_path.name)
    if match is None:
        raise ValueError(f"Unsupported zip filename format: {zip_path.name}")
    return match.group("symbol"), match.group("date")


def _default_bt_symbol(symbol: str) -> str:
    for quote in ("USDT", "USDC", "BUSD", "FDUSD", "BTC", "ETH", "BNB"):
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return f"{symbol[: -len(quote)]}/{quote}"
    return symbol


def _in_window(timestamp_ms: int, start_ms: Optional[int], end_ms: Optional[int]) -> bool:
    if start_ms is not None and timestamp_ms < start_ms:
        return False
    if end_ms is not None and timestamp_ms > end_ms:
        return False
    return True


def _lookup_latency_ms(
    timestamp_ms: int, lookup_ts: list[int], lookup_latency: list[int]
) -> int | None:
    if not lookup_ts:
        return None
    index = bisect.bisect_right(lookup_ts, timestamp_ms) - 1
    if index < 0:
        return None
    return lookup_latency[index]


def _lookup_book_row(
    timestamp_ms: int, book_event_times: list[int], book_rows: list[_BookRow]
) -> _BookRow | None:
    index = bisect.bisect_right(book_event_times, timestamp_ms) - 1
    if index < 0:
        return None
    return book_rows[index]


def _format_decimal(value: float) -> str:
    return format(value, ".15g")


def _fuse_depth_events(depth_array: np.ndarray, tick_size: float, lot_size: float) -> np.ndarray:
    if len(depth_array) == 0:
        return depth_array
    if FuseMarketDepth is None:
        fused = depth_array.copy()
        fused["ev"] = (fused["ev"] & ~np.uint64(DEPTH_BBO_EVENT)) | np.uint64(DEPTH_EVENT)
        return fused

    fuse = FuseMarketDepth(float(tick_size), float(lot_size))
    try:
        for index in range(len(depth_array)):
            fuse.process_event(depth_array, index, True)
        return np.array(fuse.fused_events, dtype=EVENT_DTYPE, copy=True)
    finally:
        fuse.close()


def _correct_local_timestamp(base_array: np.ndarray, base_latency_ns: int = 0) -> np.ndarray:
    if len(base_array) == 0:
        return base_array
    min_latency = int(np.min(base_array["local_ts"] - base_array["exch_ts"]))
    if min_latency >= 0:
        return base_array
    corrected = base_array.copy()
    corrected["local_ts"] += -min_latency + int(base_latency_ns)
    return corrected


def _correct_event_order(base_array: np.ndarray) -> np.ndarray:
    sorted_exch_index = np.argsort(base_array["exch_ts"], kind="mergesort")
    sorted_local_index = np.argsort(base_array["local_ts"], kind="mergesort")
    output = np.zeros(len(base_array) * 2, dtype=EVENT_DTYPE)

    out_pos = 0
    exch_pos = 0
    local_pos = 0
    total = len(base_array)

    while exch_pos < total or local_pos < total:
        exch_row = base_array[sorted_exch_index[exch_pos]] if exch_pos < total else None
        local_row = base_array[sorted_local_index[local_pos]] if local_pos < total else None

        if exch_row is not None and local_row is not None:
            same_event = (
                exch_row["ev"] == local_row["ev"]
                and exch_row["exch_ts"] == local_row["exch_ts"]
                and exch_row["local_ts"] == local_row["local_ts"]
                and exch_row["px"] == local_row["px"]
                and exch_row["qty"] == local_row["qty"]
            )
            if same_event:
                output[out_pos] = exch_row
                output[out_pos]["ev"] = int(output[out_pos]["ev"]) | EXCH_EVENT | LOCAL_EVENT
                out_pos += 1
                exch_pos += 1
                local_pos += 1
                continue

            if exch_row["exch_ts"] < local_row["exch_ts"] or (
                exch_row["exch_ts"] == local_row["exch_ts"]
                and exch_row["local_ts"] < local_row["local_ts"]
            ):
                output[out_pos] = exch_row
                output[out_pos]["ev"] = int(output[out_pos]["ev"]) | EXCH_EVENT
                out_pos += 1
                exch_pos += 1
                continue

            output[out_pos] = local_row
            output[out_pos]["ev"] = int(output[out_pos]["ev"]) | LOCAL_EVENT
            out_pos += 1
            local_pos += 1
            continue

        if exch_row is not None:
            output[out_pos] = exch_row
            output[out_pos]["ev"] = int(output[out_pos]["ev"]) | EXCH_EVENT
            out_pos += 1
            exch_pos += 1
            continue

        output[out_pos] = local_row
        output[out_pos]["ev"] = int(output[out_pos]["ev"]) | LOCAL_EVENT
        out_pos += 1
        local_pos += 1

    return output[:out_pos]
