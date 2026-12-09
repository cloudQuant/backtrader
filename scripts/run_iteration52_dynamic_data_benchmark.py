#!/usr/bin/env python
"""Unified scale & memory benchmark suite (B0..B6) for Iteration 52.

Covers:
  - B0: 100-contract single-file smoke + lifecycle/option settlement + unsettled failure check
  - B1: 100k catalog resident footprint (<=128 MiB), 3-round paired alternating 10k vs 100k
        steady-state latency & zero-full-scan gates, RLIMIT_NOFILE single-file handle check
  - B2: 10-year synthetic weekday daily (2,608 sessions, 100,000 contracts, 2,500,000 bars,
        tail 84 idle sessions, 120 long/short cash-settled options, <=256 weakref probes,
        sealed-shell zeroing, and early-vs-late steady RSS stability)
  - B3: 20-day x 240-min intraday stress (3,200 contracts, 3,840,000 bars, peak 1,000 live)
  - B4: 6 isolated subprocess runs (Q=10k/100k/1M x tradehistory=False/True) + full 1M
        streaming export + >=100 cross-segment filtered cursor queries + EXPLAIN QUERY PLAN
        + HistoryReader-only runtime graph GC check
  - B5: 2 isolated subprocess runs (200,000 partial execution bits x tradehistory=False/True)
        verifying <=8,192 & <=32 MiB active _BoundedExBitRing / TradeHistory retention
  - B6: 50,000-order bracket (10k x 3) + OCO (10k x 2) rotation + 4 edge counterexamples

Usage:
    /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python \
        scripts/run_iteration52_dynamic_data_benchmark.py --profile ALL \
        --workdir /tmp/bt_iter52_bench --output-json /tmp/bt_iter52_bench/report.json
"""

from __future__ import annotations

import argparse
import datetime
import gc
import json
import math
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import time
import tracemalloc
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import backtrader as bt  # noqa: E402
from backtrader.commissions import BacktestOptionCommInfo  # noqa: E402
from backtrader.errors import SettlementError  # noqa: E402
from backtrader.fillers import FixedSize  # noqa: E402
from backtrader.feeds import (  # noqa: E402
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    InstrumentStatus,
    OptionType,
    RetirementPolicy,
    SettlementEvent,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
)
from backtrader.history_archive import (  # noqa: E402
    HistoryPolicy,
    HistoryReader,
    RunArchiveStatus,
)
from scripts.iteration52_dataset_gen import (  # noqa: E402
    CSV_HEADER_BYTES,
    generate_b0_smoke_dataset,
    generate_b1_catalog_scaling_dataset,
    generate_b2_ten_year_daily_dataset,
    generate_b3_minute_stress_dataset,
    generate_single_feed_order_stress_dataset,
)

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
MAX_PEAK_RSS_BYTES = 2 * GIB
MAX_CATALOG_100K_BYTES = 128 * MIB
MAX_PENDING_FLUSH_ROWS = 8192
MAX_PENDING_FLUSH_BYTES = 32 * MIB
MAX_LIVE_NOTIF_CLONES = 4096
MAX_ACTIVE_DETAIL_ITEMS = 8192
MAX_ACTIVE_DETAIL_BYTES = 32 * MIB
MAX_QUERY_CACHE_BYTES = 32 * MIB
_SMA: Any = bt.ind.SMA
_EMA: Any = bt.ind.EMA


def get_process_tree_rss_bytes(proc: Optional[psutil.Process] = None) -> int:
    """Return RSS in bytes of the current process plus all recursive child processes."""
    p = proc if proc is not None else psutil.Process(os.getpid())
    total = 0
    try:
        total += int(p.memory_info().rss)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0
    try:
        for child in p.children(recursive=True):
            try:
                total += int(child.memory_info().rss)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return total


def get_open_fd_count(proc: Optional[psutil.Process] = None) -> int:
    """Return open file descriptor count for the current process."""
    p = proc if proc is not None else psutil.Process(os.getpid())
    num_fds_fn = getattr(p, "num_fds", None)
    if callable(num_fds_fn):
        return int(num_fds_fn())
    return 0


def percentile_sorted(sorted_vals: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) from a pre-sorted sequence."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def sqlite_disk_sizes(db_path: str) -> Dict[str, int]:
    """Return on-disk byte sizes of SQLite main database and -wal/-shm files."""
    db_b = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    wal_p = f"{db_path}-wal"
    shm_p = f"{db_path}-shm"
    wal_b = os.path.getsize(wal_p) if os.path.exists(wal_p) else 0
    shm_b = os.path.getsize(shm_p) if os.path.exists(shm_p) else 0
    return {"db_bytes": int(db_b), "wal_bytes": int(wal_b), "shm_bytes": int(shm_b)}


def capture_stop_watermarks(strat: Any) -> Dict[str, int]:
    """Capture scalar peak watermarks & archived_shell_count in Strategy.stop() without holding refs."""
    out: Dict[str, int] = {}
    mgr = getattr(strat, "_archive_manager", None)
    if mgr is not None:
        out["peak_live_notif_clones"] = int(mgr.peak_live_notif_clones)
        out["peak_submit_notif_clones"] = int(mgr.peak_submit_notif_clones)
        out["peak_match_notif_clones"] = int(mgr.peak_match_notif_clones)
        out["peak_pending_flush_rows"] = int(mgr.peak_pending_flush_rows)
        out["peak_pending_flush_bytes"] = int(mgr.peak_pending_flush_bytes)
        out["spilled_notif_count"] = int(mgr.spilled_notif_count)
        out["sqlite_commits_before_stop"] = int(mgr.writer.commit_count)
    eng = getattr(getattr(strat, "env", None), "_active_dynamic_engine", None)
    if eng is not None:
        out["archived_shell_count"] = int(eng.archived_shell_count)
    return out


def collect_environment_fingerprint() -> Dict[str, Any]:
    """Capture deterministic OS, interpreter, RLIMIT_NOFILE, and git HEAD metadata."""
    soft_nofile, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        git_sha = (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), stderr=subprocess.DEVNULL
            )
            .decode("utf-8")
            .strip()
        )
    except Exception:  # pylint: disable=broad-exception-caught
        git_sha = "unknown"
    return {
        "git_head_sha": git_sha,
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count_logical": os.cpu_count(),
        "pythonhashseed": os.environ.get("PYTHONHASHSEED", "random"),
        "rlimit_nofile_soft": int(soft_nofile),
        "rlimit_nofile_hard": int(hard_nofile),
        "psutil_version": getattr(psutil, "__version__", "unknown"),
    }


def dump_catalog_bundle_jsonl(
    path: Path,
    catalog: InstrumentCatalog,
    settlement_events: Sequence[SettlementEvent] = (),
) -> None:
    """Serialize InstrumentCatalog metadata and SettlementEvents to disk for clean subprocesses."""
    with open(path, "w", encoding="utf-8") as fh:
        for row_idx in range(len(catalog)):
            meta = catalog._materialize_for_engine(  # pylint: disable=protected-access
                row_idx, at_num=float("inf")
            )
            loc = meta.source
            rec = {
                "kind": "meta",
                "instrument_id": meta.instrument_id,
                "symbol": meta.symbol,
                "venue": meta.venue,
                "asset_class": AssetClass(meta.asset_class).value,
                "known_at": float(meta.known_at),
                "effective_at": float(meta.effective_at),
                "activation_at": float(meta.activation_at),
                "order_cutoff_at": (
                    float(meta.order_cutoff_at) if meta.order_cutoff_at is not None else None
                ),
                "last_trade_at": (
                    float(meta.last_trade_at) if meta.last_trade_at is not None else None
                ),
                "expiry_at": float(meta.expiry_at) if meta.expiry_at is not None else None,
                "underlying_id": meta.underlying_id,
                "expiry_ym": meta.expiry_ym,
                "option_type": (meta.option_type.value if meta.option_type is not None else None),
                "strike": float(meta.strike),
                "multiplier": float(meta.multiplier),
                "settlement_rule": meta.settlement_rule,
                "source": (
                    {
                        "layout": loc.layout.value,
                        "path": loc.path,
                        "byte_start": int(loc.byte_start),
                        "byte_end": int(loc.byte_end),
                        "has_header": bool(loc.has_header),
                    }
                    if loc is not None
                    else None
                ),
            }
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        for sev in settlement_events:
            srec = {
                "kind": "settle",
                "instrument_id": sev.instrument_id,
                "at": float(bt.feeds.coerce_timestamp_num(sev.at, "at")),
                "underlying_settlement_price": float(sev.underlying_settlement_price),
                "settle_commission_per_contract": float(sev.settle_commission_per_contract),
            }
            fh.write(json.dumps(srec, separators=(",", ":")) + "\n")


def load_catalog_bundle_jsonl(
    path: Path,
) -> Tuple[InstrumentCatalog, Tuple[SettlementEvent, ...]]:
    """Stream InstrumentCatalog and SettlementEvents from disk without materializing 100k list."""
    settlements: List[SettlementEvent] = []

    def _stream_metas() -> Any:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                obj = json.loads(raw)
                if obj["kind"] == "meta":
                    src_raw = obj["source"]
                    locator = (
                        SourceLocator(
                            layout=SourceLayout(src_raw["layout"]),
                            path=src_raw["path"],
                            byte_start=int(src_raw["byte_start"]),
                            byte_end=int(src_raw["byte_end"]),
                            has_header=bool(src_raw["has_header"]),
                        )
                        if src_raw is not None
                        else None
                    )
                    opt_raw = obj["option_type"]
                    yield InstrumentMetadata(
                        instrument_id=obj["instrument_id"],
                        symbol=obj["symbol"],
                        venue=obj["venue"],
                        asset_class=AssetClass(obj["asset_class"]),
                        known_at=float(obj["known_at"]),
                        effective_at=float(obj["effective_at"]),
                        activation_at=float(obj["activation_at"]),
                        order_cutoff_at=obj["order_cutoff_at"],
                        last_trade_at=obj["last_trade_at"],
                        expiry_at=obj["expiry_at"],
                        underlying_id=obj["underlying_id"],
                        expiry_ym=obj["expiry_ym"],
                        option_type=OptionType(opt_raw) if opt_raw else None,
                        strike=float(obj["strike"]),
                        multiplier=float(obj["multiplier"]),
                        settlement_rule=obj["settlement_rule"],
                        source=locator,
                    )
                else:
                    settlements.append(
                        SettlementEvent(
                            instrument_id=obj["instrument_id"],
                            at=float(obj["at"]),
                            underlying_settlement_price=float(obj["underlying_settlement_price"]),
                            settle_commission_per_contract=float(
                                obj["settle_commission_per_contract"]
                            ),
                        )
                    )

    catalog = InstrumentCatalog(_stream_metas())
    return catalog, tuple(settlements)


def invoke_subrun(subrun_name: str, payload: Dict[str, Any], timeout_sec: int = 1800) -> Any:
    """Execute an isolated sub-benchmark in a fresh Python child process and return JSON output."""
    payload_json = json.dumps(payload, separators=(",", ":"))
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--subrun",
        subrun_name,
        "--subrun-payload",
        payload_json,
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Subrun {subrun_name!r} failed (exit={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("{") and ln.endswith("}"):
            return json.loads(ln)
    raise RuntimeError(f"Subrun {subrun_name!r} produced no JSON line:\n{proc.stdout[-2000:]}")


# ============================================================================
# B0 Smoke Benchmark
# ============================================================================


class _B0SmokeStrategy(bt.Strategy):
    def __init__(self) -> None:
        self._entered: Dict[str, int] = {}
        self._limit_placed: set[str] = set()
        self.expired_cutoff_orders: int = 0
        self.completed_orders: int = 0
        self.same_bar_close_zero_settle_checked: bool = False
        self.settlement_outcomes: Dict[str, Tuple[float, float, float]] = {}
        self.peak_active: int = 0
        self.peak_rss_bytes: int = 0
        self._proc = psutil.Process(os.getpid())

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {"sma3": _SMA(data.close, period=3)}

    def notify_order(self, order: Any) -> None:
        if order.status == bt.Order.Completed:
            self.completed_orders += 1
        elif order.status == bt.Order.Expired:
            self.expired_cutoff_orders += 1

    def notify_data_state(self, event: Any) -> None:
        if event.to_state in (InstrumentStatus.DRAINING, InstrumentStatus.ARCHIVED):
            self._entered.pop(event.instrument_id, None)
            self._limit_placed.discard(event.instrument_id)
        if event.settlement is not None:
            s = event.settlement
            self.settlement_outcomes[event.instrument_id] = (
                float(s.settled_long_size),
                float(s.settled_short_size),
                float(s.net_cash_delta),
            )
            if event.instrument_id == "B0_OPT_00000":
                assert abs(s.settled_long_size) <= 1e-12 and abs(s.settled_short_size) <= 1e-12
                self.same_bar_close_zero_settle_checked = True

    def next(self) -> None:
        step = len(self)
        act = self.active_datas
        self.peak_active = max(self.peak_active, len(act))
        self.peak_rss_bytes = max(self.peak_rss_bytes, get_process_tree_rss_bytes(self._proc))

        for data in act:
            inst_id = data.instrument_id
            idx = int(inst_id.rsplit("_", 1)[1])
            if data.asset_class == "option":
                if inst_id not in self._entered:
                    self._entered[inst_id] = step
                    if (idx // 5) % 2 == 0:
                        self.buy_instrument(inst_id, size=1, tradeid=10 + (idx % 3))
                    else:
                        self.sell_instrument(inst_id, size=1, tradeid=20 + (idx % 3))
                elif idx == 0 and step - self._entered[inst_id] == 4:
                    # Close via Order.Close before cutoff so terminal close / zero settlement runs
                    self._entered[inst_id] = 999999
                    self.close_instrument(inst_id, exectype=bt.Order.Close, tradeid=10 + (idx % 3))
            else:
                if idx % 5 == 1:
                    if inst_id not in self._entered:
                        self._entered[inst_id] = step
                        self.buy_instrument(inst_id, size=2, tradeid=1)
                    elif step - self._entered[inst_id] == 2:
                        self._entered[inst_id] = 999999
                        self.close_instrument(inst_id, tradeid=1)
                elif idx % 5 == 2 and inst_id not in self._limit_placed:
                    self._limit_placed.add(inst_id)
                    # Deep out-of-market buy limit carried into last_trade_at -> Stage 4b Expired
                    self.buy_instrument(
                        inst_id, size=1, exectype=bt.Order.Limit, price=0.5, tradeid=2
                    )

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


class _B0UnsettledFailStrategy(bt.Strategy):
    def __init__(self) -> None:
        self.bought = False

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {"sma2": _SMA(data.close, period=2)}

    def next(self) -> None:
        if not self.bought:
            for data in self.active_datas:
                if data.asset_class == "stock":
                    self.bought = True
                    self.buy_instrument(data.instrument_id, size=1)
                    break


def _subrun_b0_positive(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    fd_before = get_open_fd_count(proc)
    catalog, settlements = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    db_path = payload["db_path"]
    factory = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1)

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(1_000_000.0)
    cerebro.broker.set_shortcash(True)
    cerebro.broker.setcommission(
        commission=0.01, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.broker.addcommissioninfo(
        BacktestOptionCommInfo(
            mult=10.0,
            open_commission=0.5,
            close_commission=0.5,
            settle_commission=0.5,
            seller_margin=500.0,
        ),
        name="option",
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    master_feed = bt.feeds.GenericCSVData(
        dataname=payload["master_csv"],
        dtformat="%Y-%m-%d",
        timeframe=bt.TimeFrame.Days,
        compression=1,
        openinterest=6,
        sessionend=datetime.time(0, 0, 0),
    )
    cerebro.adddata(master_feed, name="MASTER")
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
        settlement_events=settlements,
        fixed_window_budget=32,
    )
    cerebro.addstrategy(_B0SmokeStrategy)

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))
    fd_after = get_open_fd_count(proc)
    db_sizes = sqlite_disk_sizes(db_path)

    with HistoryReader(db_path, run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        archived_evs = sum(
            1
            for ev in reader.iter_data_events(to_state="ARCHIVED", page_size=500).items
            if ev.to_state == "ARCHIVED"
        )
        settle_rows = len(reader.iter_settlements(page_size=200).items)

    assert meta.status == RunArchiveStatus.COMPLETED
    assert archived_evs == 100, f"Expected 100 archived contracts, got {archived_evs}"
    assert settle_rows == 20, f"Expected 20 option settlement rows, got {settle_rows}"
    assert strat.expired_cutoff_orders > 0
    assert strat.same_bar_close_zero_settle_checked
    assert strat.stop_watermarks.get("archived_shell_count", 0) == 0
    assert factory.metrics.open_handles == 0
    assert factory.metrics.peak_open_handles <= 10 + 16
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    return {
        "elapsed_seconds": round(elapsed, 4),
        "peak_rss_bytes": peak_rss,
        "peak_active": strat.peak_active,
        "peak_open_handles": factory.metrics.peak_open_handles,
        "final_open_handles": factory.metrics.open_handles,
        "factory_calls": factory.metrics.factory_calls,
        "rows_parsed": factory.metrics.rows_parsed,
        "completed_orders": strat.completed_orders,
        "expired_cutoff_orders": strat.expired_cutoff_orders,
        "archived_contracts": archived_evs,
        "archived_shell_count": strat.stop_watermarks.get("archived_shell_count", 0),
        "settlement_rows": settle_rows,
        "fd_before": fd_before,
        "fd_after": fd_after,
        "sqlite_sizes": db_sizes,
        "run_status": meta.status.value,
    }


def _subrun_b0_negative(payload: Dict[str, Any]) -> Dict[str, Any]:
    catalog, settlements = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    db_path = payload["db_path"]
    factory = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1)

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(100_000.0)
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    master_feed = bt.feeds.GenericCSVData(
        dataname=payload["master_csv"],
        dtformat="%Y-%m-%d",
        timeframe=bt.TimeFrame.Days,
        compression=1,
        openinterest=6,
        sessionend=datetime.time(0, 0, 0),
    )
    cerebro.adddata(master_feed, name="MASTER")
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        retirement_policy=RetirementPolicy(require_zero_position_without_settlement=True),
        settlement_events=settlements,
    )
    cerebro.addstrategy(_B0UnsettledFailStrategy)

    caught_err = ""
    try:
        cerebro.run()
    except SettlementError as exc:
        caught_err = str(exc)

    assert caught_err, "Expected SettlementError for unsettled stock position at retirement"
    assert factory.metrics.open_handles == 0
    with HistoryReader(db_path) as reader:
        meta = reader.get_run_meta()
    assert meta.status == RunArchiveStatus.INCOMPLETE
    return {
        "caught_settlement_error": True,
        "error_excerpt": caught_err[:160],
        "final_open_handles": factory.metrics.open_handles,
        "run_status": meta.status.value,
        "last_committed_seq": meta.last_committed_seq,
    }


def run_profile_b0(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B0"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        bundle = generate_b0_smoke_dataset(str(pdir / "dataset"))
        assert bundle.catalog is not None
        cat_jsonl = pdir / "b0_catalog.jsonl"
        dump_catalog_bundle_jsonl(cat_jsonl, bundle.catalog, bundle.settlement_events)
        pos_res = invoke_subrun(
            "b0_positive",
            {
                "catalog_jsonl": str(cat_jsonl),
                "master_csv": bundle.master_csv_path,
                "db_path": str(pdir / "b0_pos.sqlite"),
            },
        )
        neg_res = invoke_subrun(
            "b0_negative",
            {
                "catalog_jsonl": str(cat_jsonl),
                "master_csv": bundle.master_csv_path,
                "db_path": str(pdir / "b0_neg.sqlite"),
            },
        )
        return {
            "profile": "B0",
            "status": "PASS",
            "evidence_mode": bundle.evidence_mode,
            "dataset": {
                "generation_seconds": round(bundle.generation_seconds, 4),
                "file_count": bundle.file_count,
                "total_disk_bytes": bundle.total_disk_bytes,
                "manifest_sha256": bundle.manifest_sha256,
                "calendar_sha256": bundle.calendar_sha256,
            },
            "positive_run": pos_res,
            "unsettled_failure_check": neg_res,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B1 Catalog Scaling & 100k Footprint Benchmark
# ============================================================================


def _subrun_b1_catalog_footprint(payload: Dict[str, Any]) -> Dict[str, Any]:
    n_items = int(payload["catalog_size"])
    base_dt = datetime.datetime(2025, 1, 2, 9, 30)
    metas = [
        InstrumentMetadata(
            instrument_id=f"CAT_MEM_{i:06d}",
            symbol=f"SYM_{i % 5000:04d}",
            venue="SYNTH",
            asset_class=AssetClass.OPTION if (i % 2 == 0) else AssetClass.FUTURES,
            known_at=base_dt + datetime.timedelta(minutes=i % 10000),
            effective_at=base_dt + datetime.timedelta(minutes=i % 10000),
            activation_at=base_dt + datetime.timedelta(minutes=i % 10000),
            order_cutoff_at=base_dt + datetime.timedelta(days=30),
            last_trade_at=base_dt + datetime.timedelta(days=30),
            expiry_at=base_dt + datetime.timedelta(days=30),
            underlying_id="IDX000300",
            expiry_ym="202612",
            option_type=(
                (OptionType.CALL if (i // 2) % 2 == 0 else OptionType.PUT) if (i % 2 == 0) else None
            ),
            strike=4000.0 + (i % 100) * 10.0,
            multiplier=100.0,
            source=SourceLocator(
                layout=SourceLayout.SHARD_BYTE_RANGE,
                path="/tmp/synth_shard_00.csv",
                byte_start=(i % 1000) * 4096,
                byte_end=((i % 1000) + 1) * 4096,
                has_header=False,
            ),
        )
        for i in range(n_items)
    ]

    proc = psutil.Process(os.getpid())
    gc.collect()
    rss_before_with_list = get_process_tree_rss_bytes(proc)
    tracemalloc.start()
    catalog = InstrumentCatalog(metas)
    cursor = catalog.new_event_cursor()
    del metas
    gc.collect()
    tm_current, tm_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_after = get_process_tree_rss_bytes(proc)
    rss_delta = max(0, rss_after - rss_before_with_list)

    assert len(catalog) == n_items
    assert cursor.peek_next_dt() is not None
    assert (
        tm_current <= MAX_CATALOG_100K_BYTES
    ), f"100k catalog tracemalloc current {tm_current} > 128 MiB"
    assert rss_delta <= MAX_CATALOG_100K_BYTES, f"100k catalog RSS delta {rss_delta} > 128 MiB"

    return {
        "catalog_size": n_items,
        "tracemalloc_current_bytes": int(tm_current),
        "tracemalloc_peak_bytes": int(tm_peak),
        "rss_delta_bytes": int(rss_delta),
        "rss_after_bytes": int(rss_after),
        "limit_bytes": MAX_CATALOG_100K_BYTES,
    }


class _B1SteadyScalingStrategy(bt.Strategy):
    params = (
        ("warmup_bars", 100),
        ("measured_bars", 1000),
        ("steady_positions", 50),
    )

    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self.peak_rss_bytes: int = 0
        self._last_step_end_ns: int = 0
        self.measured_step_ns: List[int] = []
        self.valuation_mismatches: int = 0
        self.opened_steady: bool = False
        self.toggle_open: bool = False

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {
            "sma5": _SMA(data.close, period=5),
            "ema5": _EMA(data.close, period=5),
        }

    def next(self) -> None:
        now_ns = time.perf_counter_ns()
        step = len(self)
        act = self.active_datas

        if step == 20 and not self.opened_steady:
            self.opened_steady = True
            for d in act[: int(self.p.steady_positions)]:
                self.buy_instrument(d.instrument_id, size=1)

        if self.p.warmup_bars < step <= (self.p.warmup_bars + self.p.measured_bars):
            if self._last_step_end_ns > 0:
                self.measured_step_ns.append(now_ns - self._last_step_end_ns)
            expected_pos = int(self.p.steady_positions) + (1 if self.toggle_open else 0)
            if int(self.broker.last_step_valuation_items) != expected_pos:
                self.valuation_mismatches += 1

            # Exercise O(1) active lookup + 1 alternating order on contract 99
            probe = self.get_active_data("B1_ACT_000099")
            assert probe is not None
            if not self.toggle_open:
                self.buy_instrument("B1_ACT_000099", size=1)
                self.toggle_open = True
            else:
                self.sell_instrument("B1_ACT_000099", size=1)
                self.toggle_open = False

            if step % 100 == 0:
                self.peak_rss_bytes = max(
                    self.peak_rss_bytes, get_process_tree_rss_bytes(self._proc)
                )

        self._last_step_end_ns = time.perf_counter_ns()


def _subrun_b1_single(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    catalog, _ = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    db_path = payload["db_path"]
    factory = StreamingCSVFeedFactory(
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        max_open_shard_handles=64,
    )

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(50_000_000.0)
    cerebro.broker.setcommission(
        commission=0.01, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    master_feed = bt.feeds.GenericCSVData(
        dataname=payload["master_csv"],
        dtformat="%Y-%m-%d %H:%M:%S",
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        openinterest=6,
    )
    cerebro.adddata(master_feed, name="MASTER")
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        fixed_window_budget=32,
    )
    cerebro.addstrategy(
        _B1SteadyScalingStrategy,
        warmup_bars=int(payload["warmup_bars"]),
        measured_bars=int(payload["measured_bars"]),
        steady_positions=50,
    )

    gc.collect()
    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))

    assert catalog.full_scan_count == 0, f"full_scan_count={catalog.full_scan_count} != 0"
    assert (
        strat.valuation_mismatches == 0
    ), f"valuation_mismatches={strat.valuation_mismatches} != 0"
    assert len(strat.measured_step_ns) >= int(payload["measured_bars"]) - 1
    assert factory.metrics.factory_calls == int(payload["active_count"])
    assert factory.shard_pool.open_handle_count == 0
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    sorted_us = sorted(ns / 1000.0 for ns in strat.measured_step_ns)
    med_us = percentile_sorted(sorted_us, 50.0)
    p95_us = percentile_sorted(sorted_us, 95.0)
    return {
        "catalog_size": len(catalog),
        "elapsed_seconds": round(elapsed, 4),
        "measured_steps": len(sorted_us),
        "step_median_us": round(med_us, 2),
        "step_p95_us": round(p95_us, 2),
        "full_scan_count": catalog.full_scan_count,
        "valuation_mismatches": strat.valuation_mismatches,
        "factory_calls": factory.metrics.factory_calls,
        "peak_open_handles": factory.metrics.peak_open_handles,
        "peak_rss_bytes": peak_rss,
        "sqlite_sizes": sqlite_disk_sizes(db_path),
    }


class _B1SingleFileHandleStrategy(bt.Strategy):
    def __init__(self) -> None:
        self.max_active: int = 0

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {"sma3": _SMA(data.close, period=3)}

    def next(self) -> None:
        self.max_active = max(self.max_active, len(self.active_datas))


def _subrun_b1_single_file_handles(payload: Dict[str, Any]) -> Dict[str, Any]:
    soft_nofile, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    active_n = int(payload["active_count"])
    if soft_nofile < active_n + 64:
        return {
            "mode": "fallback_shard_pool_reported",
            "rlimit_nofile_soft": int(soft_nofile),
            "required_nofile": active_n + 64,
        }

    root = Path(payload["dir"])
    inst_dir = root / "sf_inst"
    inst_dir.mkdir(parents=True, exist_ok=True)
    cohort_size = 50
    num_cohorts = max(1, (active_n + cohort_size - 1) // cohort_size)
    num_bars = 10 + num_cohorts + 2
    base_dt = datetime.datetime(2025, 2, 3, 9, 30)
    dts = [base_dt + datetime.timedelta(minutes=i) for i in range(num_bars)]

    master_csv = root / "sf_master.csv"
    with open(master_csv, "wb") as mfh:
        mfh.write(CSV_HEADER_BYTES)
        for ts in dts:
            mfh.write(f"{ts.strftime('%Y-%m-%d %H:%M:%S')},100,101,99,100,1000,0\n".encode("ascii"))

    metas: List[InstrumentMetadata] = []
    cohort_payloads: Dict[int, bytes] = {}
    for c_idx in range(num_cohorts):
        end_bar = 10 + c_idx
        bar_bytes = bytearray(CSV_HEADER_BYTES)
        for ts in dts[: end_bar + 1]:
            bar_bytes.extend(
                f"{ts.strftime('%Y-%m-%d %H:%M:%S')},50,51,49,50,100,0\n".encode("ascii")
            )
        cohort_payloads[c_idx] = bytes(bar_bytes)

    for idx in range(active_n):
        c_idx = idx // cohort_size
        end_bar = 10 + c_idx
        inst_id = f"B1_SF_{idx:05d}"
        fp = inst_dir / f"{inst_id}.csv"
        fp.write_bytes(cohort_payloads[c_idx])
        metas.append(
            InstrumentMetadata(
                instrument_id=inst_id,
                symbol=inst_id,
                venue="SYNTH",
                asset_class=AssetClass.STOCK,
                known_at=dts[0],
                effective_at=dts[0],
                activation_at=dts[0],
                order_cutoff_at=dts[end_bar - 1],
                last_trade_at=dts[end_bar],
                source=SourceLocator(
                    layout=SourceLayout.SINGLE_FILE,
                    path=str(fp),
                    has_header=True,
                ),
            )
        )

    proc = psutil.Process(os.getpid())
    fd_before = get_open_fd_count(proc)
    factory = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=1)
    db_path = str(root / "sf.sqlite")
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    cerebro.adddata(
        bt.feeds.GenericCSVData(
            dataname=str(master_csv),
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        ),
        name="MASTER",
    )
    cerebro.add_dynamic_universe(catalog=InstrumentCatalog(metas), feed_factory=factory)
    cerebro.addstrategy(_B1SingleFileHandleStrategy)
    strat = cerebro.run()[0]
    fd_after = get_open_fd_count(proc)

    assert strat.max_active == active_n
    assert factory.metrics.peak_open_handles <= active_n + 16
    assert factory.metrics.open_handles == 0

    return {
        "mode": "single_file_direct",
        "rlimit_nofile_soft": int(soft_nofile),
        "active_count": active_n,
        "peak_open_handles": factory.metrics.peak_open_handles,
        "final_open_handles": factory.metrics.open_handles,
        "fd_before": fd_before,
        "fd_after": fd_after,
    }


def run_profile_b1(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B1"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        footprint_100k = invoke_subrun("b1_catalog_footprint", {"catalog_size": 100000})

        bundles = generate_b1_catalog_scaling_dataset(
            str(pdir / "dataset"),
            catalog_sizes=(1000, 10000, 100000),
            active_count=1000,
            warmup_bars=100,
            measured_bars=1000,
        )
        cat_paths: Dict[int, Path] = {}
        for n_sz, bdl in bundles.items():
            assert bdl.catalog is not None
            cp = pdir / f"b1_cat_{n_sz}.jsonl"
            dump_catalog_bundle_jsonl(cp, bdl.catalog)
            cat_paths[n_sz] = cp

        master_csv = bundles[1000].master_csv_path
        run_1k = invoke_subrun(
            "b1_single",
            {
                "catalog_jsonl": str(cat_paths[1000]),
                "master_csv": master_csv,
                "db_path": str(pdir / "b1_1k.sqlite"),
                "active_count": 1000,
                "warmup_bars": 100,
                "measured_bars": 1000,
            },
        )

        # 3 paired alternating rounds: (10k, 100k), (100k, 10k), (10k, 100k)
        rounds_10k: List[Dict[str, Any]] = []
        rounds_100k: List[Dict[str, Any]] = []
        round_pairs: List[Dict[str, Any]] = []
        schedule = [(10000, 100000), (100000, 10000), (10000, 100000)]

        for r_idx, (first_n, second_n) in enumerate(schedule, start=1):
            res_map: Dict[int, Dict[str, Any]] = {}
            for cur_n in (first_n, second_n):
                db_p = pdir / f"b1_r{r_idx}_{cur_n}.sqlite"
                res = invoke_subrun(
                    "b1_single",
                    {
                        "catalog_jsonl": str(cat_paths[cur_n]),
                        "master_csv": master_csv,
                        "db_path": str(db_p),
                        "active_count": 1000,
                        "warmup_bars": 100,
                        "measured_bars": 1000,
                    },
                )
                res_map[cur_n] = res
                if not keep_artifacts:
                    for ext in ("", "-wal", "-shm"):
                        fp = Path(f"{db_p}{ext}")
                        if fp.exists():
                            fp.unlink()
            r10 = res_map[10000]
            r100 = res_map[100000]
            rounds_10k.append(r10)
            rounds_100k.append(r100)
            round_pairs.append(
                {
                    "round": r_idx,
                    "order": f"{first_n}->{second_n}",
                    "median_us_10k": r10["step_median_us"],
                    "median_us_100k": r100["step_median_us"],
                    "median_ratio": round(r100["step_median_us"] / r10["step_median_us"], 4),
                    "p95_us_10k": r10["step_p95_us"],
                    "p95_us_100k": r100["step_p95_us"],
                    "p95_ratio": round(r100["step_p95_us"] / r10["step_p95_us"], 4),
                }
            )

        agg_median_ratio = statistics.median([rp["median_ratio"] for rp in round_pairs])
        agg_p95_ratio = statistics.median([rp["p95_ratio"] for rp in round_pairs])
        assert agg_median_ratio <= 1.20, f"B1 100k/10k median ratio {agg_median_ratio:.4f} > 1.20"
        assert agg_p95_ratio <= 1.25, f"B1 100k/10k p95 ratio {agg_p95_ratio:.4f} > 1.25"

        sf_check = invoke_subrun(
            "b1_single_file_handles",
            {"dir": str(pdir / "sf_test"), "active_count": 1000},
        )

        return {
            "profile": "B1",
            "status": "PASS",
            "evidence_mode": bundles[100000].evidence_mode,
            "dataset": {
                "generation_seconds": round(bundles[100000].generation_seconds, 4),
                "file_count": bundles[100000].file_count,
                "total_disk_bytes": bundles[100000].total_disk_bytes,
                "manifest_sha256_100k": bundles[100000].manifest_sha256,
                "calendar_sha256": bundles[100000].calendar_sha256,
            },
            "catalog_100k_footprint": footprint_100k,
            "baseline_1k": run_1k,
            "paired_rounds_10k_vs_100k": round_pairs,
            "aggregate_median_ratio_100k_vs_10k": round(agg_median_ratio, 4),
            "aggregate_p95_ratio_100k_vs_10k": round(agg_p95_ratio, 4),
            "single_file_handle_check": sf_check,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B2 10-Year Synthetic Daily (100,000 Contracts, 2,500,000 Bars)
# ============================================================================


class _B2TenYearStrategy(bt.Strategy):
    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self._last_ns: int = 0
        self.step_latencies_us: List[float] = []
        self.early_rss_samples: List[int] = []
        self.late_rss_samples: List[int] = []
        self.peak_rss_bytes: int = 0
        self.peak_active_only: int = 0
        self.peak_concurrent_live: int = 0
        self.peak_draining: int = 0
        self.peak_shard_handles: int = 0
        self.tail_idle_checked: int = 0
        self.tail_idle_nonzero_violations: int = 0

        # Bounded O(active) trading trackers
        self._open_fut_entry: Dict[str, int] = {}
        self._live_opt_entered: set[str] = set()
        self.option_settlements: int = 0
        self.long_call_settlements: int = 0
        self.short_put_settlements: int = 0
        self.archived_callbacks: int = 0

        # <=256 fixed-stride weakref probes (every 500th contract -> 200 probes, zero gc.collect!)
        self._probed_ids: set[str] = set()
        self.weakref_probes: List[Tuple[str, Any, Any]] = []
        self.tail_dead_data_weakrefs_no_gc: int = 0
        self.tail_dead_linebuf_weakrefs_no_gc: int = 0

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {
            "sma5": _SMA(data.close, period=5),
            "ema5": _EMA(data.close, period=5),
        }

    def notify_data_state(self, event: Any) -> None:
        if event.to_state == InstrumentStatus.DRAINING:
            self._open_fut_entry.pop(event.instrument_id, None)
            self._live_opt_entered.discard(event.instrument_id)
        elif event.to_state == InstrumentStatus.ARCHIVED:
            self.archived_callbacks += 1
            self._probed_ids.discard(event.instrument_id)
        if event.settlement is not None:
            self.option_settlements += 1
            if event.settlement.settled_long_size > 0:
                self.long_call_settlements += 1
            if event.settlement.settled_short_size > 0:
                self.short_put_settlements += 1

    def next(self) -> None:
        now_ns = time.perf_counter_ns()
        if self._last_ns > 0:
            self.step_latencies_us.append((now_ns - self._last_ns) / 1000.0)
        step = len(self)
        act = self.active_datas
        act_len = len(act)
        self.peak_active_only = max(self.peak_active_only, act_len)

        eng = self.env._active_dynamic_engine  # pylint: disable=protected-access
        live_scheduled = len(eng._scheduled_ids)  # pylint: disable=protected-access
        draining_len = len(eng._draining_ids)  # pylint: disable=protected-access
        self.peak_concurrent_live = max(self.peak_concurrent_live, live_scheduled)
        self.peak_draining = max(self.peak_draining, draining_len)
        pool_open = eng.feed_factory.shard_pool.open_handle_count
        self.peak_shard_handles = max(self.peak_shard_handles, pool_open)

        if step > 2524:
            self.tail_idle_checked += 1
            if act_len != 0 or live_scheduled != 0:
                self.tail_idle_nonzero_violations += 1
            if step == 2560:
                self.tail_dead_data_weakrefs_no_gc = sum(
                    1 for _id, dw, _lw in self.weakref_probes if dw() is None
                )
                self.tail_dead_linebuf_weakrefs_no_gc = sum(
                    1 for _id, _dw, lw in self.weakref_probes if lw() is None
                )

        if step % 20 == 0:
            rss = get_process_tree_rss_bytes(self._proc)
            self.peak_rss_bytes = max(self.peak_rss_bytes, rss)
            if 100 <= step <= 600:
                self.early_rss_samples.append(rss)
            elif 1950 <= step <= 2450:
                self.late_rss_samples.append(rss)

        for data in act:
            inst_id = data.instrument_id
            c_num = int(inst_id.rsplit("_", 1)[1])

            if (
                c_num % 500 == 0
                and inst_id not in self._probed_ids
                and len(self.weakref_probes) < 256
            ):
                self._probed_ids.add(inst_id)
                _ = data.close[0]  # Populate instance line alias cache before sealing
                self.weakref_probes.append(
                    (inst_id, weakref.ref(data), weakref.ref(data.lines.close))
                )

            if data.asset_class == "option":
                if inst_id not in self._live_opt_entered:
                    self._live_opt_entered.add(inst_id)
                    opt_meta = data.instrument_meta
                    if opt_meta.option_type == OptionType.CALL:
                        self.buy_instrument(inst_id, size=1, tradeid=1)
                    else:
                        self.sell_instrument(inst_id, size=1, tradeid=2)
            elif c_num % 25 == 0:
                ent = self._open_fut_entry.get(inst_id)
                if ent is None:
                    self._open_fut_entry[inst_id] = step
                    self.buy_instrument(inst_id, size=1, tradeid=1)
                elif ent > 0 and (step - ent) >= 5:
                    self._open_fut_entry[inst_id] = -1
                    self.close_instrument(inst_id, tradeid=1)

        self._last_ns = time.perf_counter_ns()

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


def _subrun_b2_catalog_tracemalloc(payload: Dict[str, Any]) -> Dict[str, int]:
    gc.collect()
    tracemalloc.start()
    catalog, _settlements = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    _probe_cur = catalog.new_event_cursor()
    gc.collect()
    tm_cat_cur, tm_cat_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(catalog) == 100000 and _probe_cur.peek_next_dt() is not None
    assert tm_cat_cur <= MAX_CATALOG_100K_BYTES
    return {
        "catalog_100k_tracemalloc_bytes": int(tm_cat_cur),
        "catalog_100k_tracemalloc_peak_bytes": int(tm_cat_peak),
    }


def _subrun_b2(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    fd_before = get_open_fd_count(proc)

    gc.collect()
    rss_before_cat = get_process_tree_rss_bytes(proc)
    catalog, settlements = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    _probe_cur = catalog.new_event_cursor()
    rss_after_cat = get_process_tree_rss_bytes(proc)
    del _probe_cur
    cat_rss_delta = max(0, rss_after_cat - rss_before_cat)
    assert (
        cat_rss_delta <= MAX_CATALOG_100K_BYTES
    ), f"B2 100k catalog pure RSS delta {cat_rss_delta} > 128 MiB"

    db_path = payload["db_path"]
    factory = StreamingCSVFeedFactory(
        timeframe=bt.TimeFrame.Days,
        compression=1,
        max_open_shard_handles=64,
    )

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(50_000_000.0)
    cerebro.broker.set_shortcash(True)
    cerebro.broker.setcommission(
        commission=0.05, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.broker.addcommissioninfo(
        BacktestOptionCommInfo(
            mult=10.0,
            open_commission=0.5,
            close_commission=0.5,
            settle_commission=0.5,
            seller_margin=500.0,
        ),
        name="option",
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    cerebro.adddata(
        bt.feeds.GenericCSVData(
            dataname=payload["master_csv"],
            dtformat="%Y-%m-%d",
            timeframe=bt.TimeFrame.Days,
            compression=1,
            openinterest=6,
            sessionend=datetime.time(0, 0, 0),
        ),
        name="MASTER",
    )
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        settlement_events=settlements,
        fixed_window_budget=64,
    )
    cerebro.addstrategy(_B2TenYearStrategy)
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="ta")

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))
    fd_after = get_open_fd_count(proc)
    db_sizes = sqlite_disk_sizes(db_path)

    early_med = int(statistics.median(strat.early_rss_samples))
    late_med = int(statistics.median(strat.late_rss_samples))
    rss_drift = late_med - early_med
    allowed_drift = max(64 * MIB, int(early_med * 0.20))

    post_dead_data = sum(1 for _id, dw, _lw in strat.weakref_probes if dw() is None)
    post_dead_lbuf = sum(1 for _id, _dw, lw in strat.weakref_probes if lw() is None)
    ta_res = strat.analyzers.ta.get_analysis()
    closed_trades_ta = int(ta_res.get("total", {}).get("closed", 0))

    with HistoryReader(db_path, run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        row_counts = {}
        for tbl in ("order_events", "fills", "trades", "data_events", "settlements"):
            cnt = reader.conn.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE run_id = ?",  # nosec B608
                (cerebro.last_run_id,),
            ).fetchone()[0]
            row_counts[tbl] = int(cnt)
        arch_db_cnt = reader.conn.execute(
            "SELECT COUNT(*) FROM data_events WHERE run_id = ? AND to_state = 'ARCHIVED'",
            (cerebro.last_run_id,),
        ).fetchone()[0]

    assert meta.status == RunArchiveStatus.COMPLETED
    assert len(strat) == 2608, f"Expected 2,608 aligned daily sessions, got {len(strat)}"
    assert catalog.full_scan_count == 0
    assert factory.metrics.factory_calls == 100000
    assert factory.metrics.rows_parsed == 2500000
    assert factory.metrics.open_handles == 0
    assert factory.shard_pool.open_handle_count == 0
    assert strat.peak_concurrent_live <= 1000
    assert strat.peak_draining <= 128
    assert strat.peak_shard_handles <= 64
    assert strat.tail_idle_checked == 84
    assert strat.tail_idle_nonzero_violations == 0
    assert strat.option_settlements == 120
    assert strat.long_call_settlements == 60
    assert strat.short_put_settlements == 60
    assert int(arch_db_cnt) == 100000
    assert row_counts["settlements"] == 120
    assert strat.stop_watermarks.get("archived_shell_count", -1) == 0
    assert len(strat.weakref_probes) == 200
    assert strat.tail_dead_data_weakrefs_no_gc == 200
    assert strat.tail_dead_linebuf_weakrefs_no_gc == 200
    assert peak_rss <= MAX_PEAK_RSS_BYTES
    assert (
        rss_drift <= allowed_drift
    ), f"B2 steady RSS drift {rss_drift} exceeded allowed {allowed_drift}"

    sorted_lat = sorted(strat.step_latencies_us)
    return {
        "archived_shell_count": strat.stop_watermarks.get("archived_shell_count", 0),
        "archive_watermarks": strat.stop_watermarks,
        "elapsed_seconds": round(elapsed, 4),
        "sessions_executed": len(strat),
        "tail_idle_sessions_verified": strat.tail_idle_checked,
        "catalog_100k_rss_delta_bytes": int(cat_rss_delta),
        "factory_calls": factory.metrics.factory_calls,
        "contract_bars_parsed": factory.metrics.rows_parsed,
        "contract_bars_per_sec": round(factory.metrics.rows_parsed / max(0.001, elapsed), 1),
        "full_scan_count": catalog.full_scan_count,
        "peak_concurrent_live": strat.peak_concurrent_live,
        "peak_active_only": strat.peak_active_only,
        "peak_draining": strat.peak_draining,
        "peak_shard_handles": strat.peak_shard_handles,
        "final_open_handles": factory.metrics.open_handles,
        "peak_rss_bytes": peak_rss,
        "early_steady_median_rss_bytes": early_med,
        "late_steady_median_rss_bytes": late_med,
        "steady_rss_delta_bytes": rss_drift,
        "allowed_steady_rss_delta_bytes": allowed_drift,
        "weakref_probes_total": len(strat.weakref_probes),
        "tail_dead_data_weakrefs_without_gc": strat.tail_dead_data_weakrefs_no_gc,
        "tail_dead_linebuf_weakrefs_without_gc": strat.tail_dead_linebuf_weakrefs_no_gc,
        "post_dead_data_weakrefs": post_dead_data,
        "post_dead_linebuf_weakrefs": post_dead_lbuf,
        "option_settlements": strat.option_settlements,
        "long_call_settlements": strat.long_call_settlements,
        "short_put_settlements": strat.short_put_settlements,
        "closed_trades_total": closed_trades_ta,
        "step_latency_us": {
            "p50": round(percentile_sorted(sorted_lat, 50.0), 2),
            "p95": round(percentile_sorted(sorted_lat, 95.0), 2),
            "p99": round(percentile_sorted(sorted_lat, 99.0), 2),
            "max": round(sorted_lat[-1], 2) if sorted_lat else 0.0,
        },
        "sqlite_row_counts": row_counts,
        "sqlite_sizes": db_sizes,
        "fd_before": fd_before,
        "fd_after": fd_after,
        "final_cash": round(float(cerebro.broker.get_cash()), 4),
        "final_value": round(float(cerebro.broker.getvalue()), 4),
        "final_reserved_margin": round(float(cerebro.broker.get_reserved_margin()), 4),
    }


def run_profile_b2(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B2"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        bundle = generate_b2_ten_year_daily_dataset(str(pdir / "dataset"))
        assert bundle.catalog is not None
        cat_jsonl = pdir / "b2_catalog.jsonl"
        dump_catalog_bundle_jsonl(cat_jsonl, bundle.catalog, bundle.settlement_events)
        tm_res = invoke_subrun(
            "b2_catalog_tracemalloc",
            {"catalog_jsonl": str(cat_jsonl)},
        )
        run_metrics = invoke_subrun(
            "b2_run",
            {
                "catalog_jsonl": str(cat_jsonl),
                "master_csv": bundle.master_csv_path,
                "db_path": str(pdir / "b2_archive.sqlite"),
            },
            timeout_sec=2400,
        )
        run_metrics.update(tm_res)
        return {
            "profile": "B2",
            "status": "PASS",
            "evidence_mode": bundle.evidence_mode,
            "synthetic_calendar_notice": (
                "Synthetic 2016-01-04..2025-12-31 weekday session calendar (2,608 sessions); "
                "does not claim real exchange 10-year historical option dataset."
            ),
            "dataset": {
                "generation_seconds": round(bundle.generation_seconds, 4),
                "file_count": bundle.file_count,
                "total_disk_bytes": bundle.total_disk_bytes,
                "manifest_sha256": bundle.manifest_sha256,
                "calendar_sha256": bundle.calendar_sha256,
            },
            "metrics": run_metrics,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B3 Intraday Minute Stress (3,200 Contracts, 3,840,000 Bars)
# ============================================================================


class _B3MinuteStressStrategy(bt.Strategy):
    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self._last_ns: int = 0
        self.step_latencies_us: List[float] = []
        self.peak_rss_bytes: int = 0
        self.peak_concurrent_live: int = 0
        self.peak_active_only: int = 0
        self.peak_draining: int = 0
        self.peak_shard_handles: int = 0
        self._open_entries: Dict[str, int] = {}
        self.archived_callbacks: int = 0

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {
            "sma5": _SMA(data.close, period=5),
            "ema5": _EMA(data.close, period=5),
        }

    def notify_data_state(self, event: Any) -> None:
        if event.to_state == InstrumentStatus.DRAINING:
            self._open_entries.pop(event.instrument_id, None)
        elif event.to_state == InstrumentStatus.ARCHIVED:
            self.archived_callbacks += 1

    def next(self) -> None:
        now_ns = time.perf_counter_ns()
        if self._last_ns > 0:
            self.step_latencies_us.append((now_ns - self._last_ns) / 1000.0)
        step = len(self)
        act = self.active_datas
        self.peak_active_only = max(self.peak_active_only, len(act))

        eng = self.env._active_dynamic_engine  # pylint: disable=protected-access
        self.peak_concurrent_live = max(
            self.peak_concurrent_live, len(eng._scheduled_ids)  # pylint: disable=protected-access
        )
        self.peak_draining = max(
            self.peak_draining, len(eng._draining_ids)  # pylint: disable=protected-access
        )
        self.peak_shard_handles = max(
            self.peak_shard_handles, eng.feed_factory.shard_pool.open_handle_count
        )

        if step % 60 == 0:
            self.peak_rss_bytes = max(self.peak_rss_bytes, get_process_tree_rss_bytes(self._proc))

        for data in act:
            inst_id = data.instrument_id
            c_num = int(inst_id.rsplit("_", 1)[1])
            if c_num % 10 == 0:
                ent = self._open_entries.get(inst_id)
                if ent is None:
                    self._open_entries[inst_id] = step
                    self.buy_instrument(inst_id, size=1, tradeid=1)
                elif ent > 0 and (step - ent) >= 60:
                    self._open_entries[inst_id] = -1
                    self.close_instrument(inst_id, tradeid=1)

        self._last_ns = time.perf_counter_ns()

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


def _subrun_b3(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    fd_before = get_open_fd_count(proc)
    catalog, _ = load_catalog_bundle_jsonl(Path(payload["catalog_jsonl"]))
    db_path = payload["db_path"]
    factory = StreamingCSVFeedFactory(
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        max_open_shard_handles=64,
    )

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(50_000_000.0)
    cerebro.broker.setcommission(
        commission=0.02, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    cerebro.adddata(
        bt.feeds.GenericCSVData(
            dataname=payload["master_csv"],
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        ),
        name="MASTER",
    )
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        fixed_window_budget=64,
    )
    cerebro.addstrategy(_B3MinuteStressStrategy)

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))
    fd_after = get_open_fd_count(proc)
    db_sizes = sqlite_disk_sizes(db_path)

    with HistoryReader(db_path, run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        arch_cnt = reader.conn.execute(
            "SELECT COUNT(*) FROM data_events WHERE run_id = ? AND to_state = 'ARCHIVED'",
            (cerebro.last_run_id,),
        ).fetchone()[0]

    assert meta.status == RunArchiveStatus.COMPLETED
    assert catalog.full_scan_count == 0
    assert factory.metrics.factory_calls == 3200
    assert factory.metrics.rows_parsed == 3840000
    assert int(arch_cnt) == 3200
    assert strat.stop_watermarks.get("archived_shell_count", -1) == 0
    assert factory.metrics.open_handles == 0
    assert factory.shard_pool.open_handle_count == 0
    assert strat.peak_concurrent_live <= 1000
    assert strat.peak_draining <= 128
    assert strat.peak_shard_handles <= 64
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    sorted_lat = sorted(strat.step_latencies_us)
    return {
        "elapsed_seconds": round(elapsed, 4),
        "minute_steps_executed": len(strat),
        "factory_calls": factory.metrics.factory_calls,
        "contract_bars_parsed": factory.metrics.rows_parsed,
        "contract_bars_per_sec": round(factory.metrics.rows_parsed / max(0.001, elapsed), 1),
        "archived_contracts": int(arch_cnt),
        "archived_shell_count": strat.stop_watermarks.get("archived_shell_count", 0),
        "full_scan_count": catalog.full_scan_count,
        "peak_concurrent_live": strat.peak_concurrent_live,
        "peak_active_only": strat.peak_active_only,
        "peak_draining": strat.peak_draining,
        "peak_shard_handles": strat.peak_shard_handles,
        "final_open_handles": factory.metrics.open_handles,
        "peak_rss_bytes": peak_rss,
        "step_latency_us": {
            "p50": round(percentile_sorted(sorted_lat, 50.0), 2),
            "p95": round(percentile_sorted(sorted_lat, 95.0), 2),
            "p99": round(percentile_sorted(sorted_lat, 99.0), 2),
            "max": round(sorted_lat[-1], 2) if sorted_lat else 0.0,
        },
        "sqlite_sizes": db_sizes,
        "fd_before": fd_before,
        "fd_after": fd_after,
    }


def run_profile_b3(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B3"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        bundle = generate_b3_minute_stress_dataset(str(pdir / "dataset"))
        assert bundle.catalog is not None
        cat_jsonl = pdir / "b3_catalog.jsonl"
        dump_catalog_bundle_jsonl(cat_jsonl, bundle.catalog)
        run_metrics = invoke_subrun(
            "b3_run",
            {
                "catalog_jsonl": str(cat_jsonl),
                "master_csv": bundle.master_csv_path,
                "db_path": str(pdir / "b3_archive.sqlite"),
            },
            timeout_sec=2400,
        )
        return {
            "profile": "B3",
            "status": "PASS",
            "evidence_mode": bundle.evidence_mode,
            "dataset": {
                "generation_seconds": round(bundle.generation_seconds, 4),
                "file_count": bundle.file_count,
                "total_disk_bytes": bundle.total_disk_bytes,
                "manifest_sha256": bundle.manifest_sha256,
                "calendar_sha256": bundle.calendar_sha256,
            },
            "metrics": run_metrics,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B4 Same-Feed Massive Orders (10k / 100k / 1M x tradehistory=False/True)
# ============================================================================


class _B4MassiveOrderStrategy(bt.Strategy):
    params = (("target_orders", 10000),)

    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self.submitted_count: int = 0
        self.completed_notifs: int = 0
        self.peak_rss_bytes: int = 0
        self.peak_wal_bytes: int = 0
        self.rss_window_100k: List[int] = []
        self.rss_window_1m: List[int] = []

    def notify_order(self, order: Any) -> None:
        if order.status == bt.Order.Completed:
            self.completed_notifs += 1

    def next(self) -> None:
        step = len(self)
        q = int(self.p.target_orders)
        if step <= q:
            if step % 2 == 1:
                self.buy(size=1)
            else:
                self.sell(size=1)
            self.submitted_count += 1

        sample_stride = 2000 if q < 1000000 else 10000
        if step % sample_stride == 0:
            rss = get_process_tree_rss_bytes(self._proc)
            self.peak_rss_bytes = max(self.peak_rss_bytes, rss)
            if 50000 <= step <= 150000:
                self.rss_window_100k.append(rss)
            elif 850000 <= step <= 950000:
                self.rss_window_1m.append(rss)
            mgr = self._archive_manager  # pylint: disable=protected-access
            if mgr is not None:
                wal_p = f"{mgr.policy.db_path}-wal"
                if os.path.exists(wal_p):
                    self.peak_wal_bytes = max(self.peak_wal_bytes, os.path.getsize(wal_p))

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


def _run_b4_backtest_core(
    *, csv_path: str, db_path: str, target_orders: int, tradehistory: bool
) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    fd_before = get_open_fd_count(proc)

    cerebro = bt.Cerebro(
        preload=False,
        runonce=False,
        exactbars=1,
        stdstats=False,
        tradehistory=tradehistory,
    )
    cerebro.broker.setcash(100_000_000.0)
    cerebro.broker.set_checksubmit(True)
    cerebro.broker.setcommission(
        commission=0.01, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    feed = bt.feeds.GenericCSVData(
        dataname=csv_path,
        dtformat="%Y-%m-%d %H:%M:%S",
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        openinterest=6,
    )
    cerebro.adddata(feed, name="B4_FEED")
    cerebro.addstrategy(_B4MassiveOrderStrategy, target_orders=target_orders)
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="ta")

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    end_rss = get_process_tree_rss_bytes(proc)
    peak_rss = max(strat.peak_rss_bytes, end_rss)

    broker = cerebro.broker
    final_pos = float(broker.getposition(feed).size)
    final_cash = float(broker.get_cash())
    expected_comm = target_orders * 0.01
    expected_cash = 100_000_000.0 - expected_comm
    ta_closed = int(strat.analyzers.ta.get_analysis().get("total", {}).get("closed", 0))

    active_orders_rem = len(broker._active_orders_by_ref)  # pylint: disable=protected-access
    broker_orders_rem = len(broker.orders)
    strat_orders_rem = len(strat._orders)  # pylint: disable=protected-access
    fee_corr_rem = len(strat.__dict__.get("_fee_correction_trades") or {})
    retained_trades = sum(
        len(tl)
        for by_k in strat._trades.values()  # pylint: disable=protected-access
        for tl in by_k.values()
    )

    assert strat.submitted_count == target_orders
    assert strat.completed_notifs == target_orders
    assert abs(final_pos) <= 1e-9
    cash_ulp_tol = max(1e-4, target_orders * 8e-9)
    assert (
        abs(final_cash - expected_cash) <= cash_ulp_tol
    ), f"Cash {final_cash} != expected {expected_cash} (tol={cash_ulp_tol})"
    wm = dict(strat.stop_watermarks)
    assert wm["peak_live_notif_clones"] <= MAX_LIVE_NOTIF_CLONES
    assert wm["peak_submit_notif_clones"] <= MAX_LIVE_NOTIF_CLONES
    assert wm["peak_match_notif_clones"] <= MAX_LIVE_NOTIF_CLONES
    assert wm["peak_pending_flush_rows"] <= MAX_PENDING_FLUSH_ROWS
    assert wm["peak_pending_flush_bytes"] <= MAX_PENDING_FLUSH_BYTES
    assert ta_closed == target_orders // 2
    assert active_orders_rem == 0
    assert broker_orders_rem == 0
    assert strat_orders_rem == 0
    assert fee_corr_rem == 0
    assert retained_trades == 0
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    run_id = str(cerebro.last_run_id)
    db_sizes = sqlite_disk_sizes(db_path)

    # AC52-34 runtime graph GC check: retain ONLY HistoryReader and verify Cerebro/Strategy/Feed GC
    reader = cerebro.get_history_reader(run_id=run_id)
    w_cerebro = weakref.ref(cerebro)
    w_strat = weakref.ref(strat)
    w_feed = weakref.ref(feed)
    w_broker = weakref.ref(broker)

    # Read archive watermarks via reader before dropping runtime objects
    meta = reader.get_run_meta()
    assert meta.status == RunArchiveStatus.COMPLETED

    rss_100k_med = (
        int(statistics.median(strat.rss_window_100k)) if strat.rss_window_100k else end_rss
    )
    rss_1m_med = int(statistics.median(strat.rss_window_1m)) if strat.rss_window_1m else end_rss
    peak_wal = strat.peak_wal_bytes

    del strat, broker, feed, cerebro
    gc.collect()
    runtime_graph_collected = (
        w_cerebro() is None and w_strat() is None and w_feed() is None and w_broker() is None
    )
    reader.close()
    assert runtime_graph_collected, "Runtime object graph leaked while holding only HistoryReader"

    fd_after = get_open_fd_count(proc)
    return {
        "target_orders": target_orders,
        "tradehistory": tradehistory,
        "run_id": run_id,
        "elapsed_seconds": round(elapsed, 4),
        "orders_per_sec": round(target_orders / max(0.001, elapsed), 1),
        "final_position": final_pos,
        "final_cash": round(final_cash, 4),
        "total_commission": round(100_000_000.0 - final_cash, 4),
        "closed_trades_analyzer": ta_closed,
        "post_run_residuals": {
            "active_orders_by_ref": active_orders_rem,
            "broker_orders": broker_orders_rem,
            "strategy_orders": strat_orders_rem,
            "fee_correction_trades": fee_corr_rem,
            "strategy_trades": retained_trades,
        },
        "archive_watermarks": wm,
        "runtime_graph_collected_with_reader_alive": runtime_graph_collected,
        "peak_rss_bytes": peak_rss,
        "end_rss_bytes": end_rss,
        "rss_window_100k_median_bytes": rss_100k_med,
        "rss_window_1m_median_bytes": rss_1m_med,
        "peak_wal_bytes_during_run": peak_wal,
        "sqlite_sizes_post_checkpoint": db_sizes,
        "last_committed_seq": meta.last_committed_seq,
        "fd_before": fd_before,
        "fd_after": fd_after,
    }


def _subrun_b4_single(payload: Dict[str, Any]) -> Dict[str, Any]:
    return _run_b4_backtest_core(
        csv_path=payload["csv_path"],
        db_path=payload["db_path"],
        target_orders=int(payload["target_orders"]),
        tradehistory=bool(payload["tradehistory"]),
    )


def _subrun_b4_verify_1m_reader(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Independent process full streaming export + >=100 cross-segment cursor queries on 1M DB."""
    proc = psutil.Process(os.getpid())
    db_path = payload["db_path"]
    run_id = payload["run_id"]
    target_orders = int(payload["target_orders"])
    tradehistory = bool(payload["tradehistory"])
    peak_rss = get_process_tree_rss_bytes(proc)
    peak_cache_bytes = 0

    t0 = time.perf_counter()
    with HistoryReader(db_path, run_id=run_id) as reader:
        meta = reader.get_run_meta()
        assert meta.status == RunArchiveStatus.COMPLETED

        # 1. Verify EXPLAIN QUERY PLAN uses covering/PK indexes without temp full-table sort
        sample_first = reader.iter_orders(page_size=5).items
        assert sample_first
        min_dt = sample_first[0].event_dt
        sql, params = reader.build_iter_orders_sql(
            eff_run_id=run_id,
            eff_snap=meta.last_committed_seq,
            last_order_ref=50000,
            instrument_id="B4_FEED",
            status_codes=(4,),
            dt_from=min_dt,
            dt_to=min_dt + 1000.0,
            limit_plus_one=201,
        )
        eqp = reader.explain_query_plan(sql, params)
        assert any("INDEX" in line.upper() for line in eqp), f"No index in EQP: {eqp}"
        assert not any(
            "TEMP B-TREE" in line.upper() for line in eqp
        ), f"Unexpected temp B-tree sort in EQP: {eqp}"

        # 2. Full streaming export across orders, order_events, fills, trades, trade_history
        orders_cnt = 0
        for idx, ord_snap in enumerate(reader.stream_orders(page_size=1000), start=1):
            orders_cnt += 1
            if idx % 50000 == 0:
                peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))
                peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)
                assert ord_snap.status == 4

        events_cnt = 0
        for idx, _ev in enumerate(reader.stream_order_events(page_size=1000), start=1):
            events_cnt += 1
            if idx % 150000 == 0:
                peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))
                peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)

        fills_cnt = 0
        fills_comm_sum = 0.0
        first_fill_dt: Optional[float] = None
        mid_fill_dt: Optional[float] = None
        tail_fill_dt: Optional[float] = None
        for idx, fl in enumerate(reader.stream_fills(page_size=1000), start=1):
            fills_cnt += 1
            fills_comm_sum += float(fl.comm)
            if idx == 1000:
                first_fill_dt = fl.dt
            elif idx == target_orders // 2:
                mid_fill_dt = fl.dt
            elif idx == target_orders - 5000:
                tail_fill_dt = fl.dt
            if idx % 50000 == 0:
                peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))
                peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)

        trades_cnt = 0
        for idx, tr in enumerate(reader.stream_trades(page_size=1000), start=1):
            trades_cnt += 1
            if idx % 50000 == 0:
                assert tr.isclosed
                peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))
                peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)

        th_cnt = 0
        for idx, _th in enumerate(reader.stream_trade_history(page_size=1000), start=1):
            th_cnt += 1
            if idx % 100000 == 0:
                peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))
                peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)

        # 3. >= 100 filtered cross-segment cursor pagination queries (early / middle / tail)
        assert first_fill_dt is not None and mid_fill_dt is not None and tail_fill_dt is not None
        one_min_num = 1.0 / 1440.0
        segment_anchors = [
            ("early", first_fill_dt, first_fill_dt + 3000 * one_min_num),
            ("middle", mid_fill_dt, mid_fill_dt + 3000 * one_min_num),
            ("tail", tail_fill_dt, tail_fill_dt + 3000 * one_min_num),
        ]
        cursor_queries_executed = 0
        cursor_rows_fetched = 0
        for _seg_name, seg_lo, seg_hi in segment_anchors:
            for offset_mult in range(10):
                dt_lo = seg_lo + offset_mult * 50 * one_min_num
                dt_hi = seg_hi + offset_mult * 50 * one_min_num
                cur: Optional[str] = None
                for _page_hop in range(4):  # 3 segments * 10 windows * 4 hops = 120 queries >= 100
                    page = reader.iter_orders(
                        instrument_id="B4_FEED",
                        status="Completed",
                        dt_from=dt_lo,
                        dt_to=dt_hi,
                        cursor=cur,
                        page_size=100,
                    )
                    cursor_queries_executed += 1
                    cursor_rows_fetched += len(page.items)
                    peak_cache_bytes = max(peak_cache_bytes, reader.cache_bytes_used)
                    if page.next_cursor is None:
                        break
                    cur = page.next_cursor

        peak_rss = max(peak_rss, get_process_tree_rss_bytes(proc))

    export_elapsed = time.perf_counter() - t0
    expected_th = target_orders if tradehistory else 0

    assert orders_cnt == target_orders, f"orders_cnt {orders_cnt} != {target_orders}"
    assert events_cnt == 3 * target_orders, f"events_cnt {events_cnt} != {3 * target_orders}"
    assert fills_cnt == target_orders, f"fills_cnt {fills_cnt} != {target_orders}"
    assert abs(fills_comm_sum - target_orders * 0.01) <= 1e-3
    assert trades_cnt == target_orders // 2, f"trades_cnt {trades_cnt} != {target_orders // 2}"
    assert th_cnt == expected_th, f"trade_history count {th_cnt} != expected {expected_th}"
    assert cursor_queries_executed >= 100
    assert cursor_rows_fetched > 0
    assert peak_cache_bytes <= MAX_QUERY_CACHE_BYTES
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    return {
        "tradehistory": tradehistory,
        "export_and_query_seconds": round(export_elapsed, 4),
        "explain_query_plan": list(eqp),
        "streamed_counts": {
            "orders": orders_cnt,
            "order_events": events_cnt,
            "fills": fills_cnt,
            "fills_commission_sum": round(fills_comm_sum, 4),
            "closed_trades": trades_cnt,
            "trade_history_steps": th_cnt,
        },
        "filtered_cursor_queries": cursor_queries_executed,
        "filtered_cursor_rows_fetched": cursor_rows_fetched,
        "peak_query_cache_bytes": peak_cache_bytes,
        "peak_reader_rss_bytes": peak_rss,
    }


def run_profile_b4(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B4"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        q_tiers = (10000, 100000, 1000000)
        datasets: Dict[int, Any] = {}
        for q in q_tiers:
            datasets[q] = generate_single_feed_order_stress_dataset(
                str(pdir / f"ds_{q}"),
                profile=f"B4_Q{q}",
                num_bars=q + 5,
                price=100.0,
                volume=100.0,
            )

        runs: List[Dict[str, Any]] = []
        reader_verifications: List[Dict[str, Any]] = []
        steady_growth_checks: Dict[str, Any] = {}

        for th in (False, True):
            tier_results: Dict[int, Dict[str, Any]] = {}
            for q in q_tiers:
                db_path = pdir / f"b4_q{q}_th{int(th)}.sqlite"
                res = invoke_subrun(
                    "b4_single",
                    {
                        "csv_path": datasets[q].master_csv_path,
                        "db_path": str(db_path),
                        "target_orders": q,
                        "tradehistory": th,
                    },
                    timeout_sec=3600,
                )
                runs.append(res)
                tier_results[q] = res

                if q == 1000000:
                    ver = invoke_subrun(
                        "b4_verify_1m_reader",
                        {
                            "db_path": str(db_path),
                            "run_id": res["run_id"],
                            "target_orders": q,
                            "tradehistory": th,
                        },
                        timeout_sec=3600,
                    )
                    reader_verifications.append(ver)

                if not keep_artifacts:
                    for ext in ("", "-wal", "-shm"):
                        fp = Path(f"{db_path}{ext}")
                        if fp.exists():
                            fp.unlink()

            # Check steady RSS delta from 100,000 -> 1,000,000 orders (both within-run & cross-run)
            r1m = tier_results[1000000]
            r100k = tier_results[100000]
            inrun_early = int(r1m["rss_window_100k_median_bytes"])
            inrun_late = int(r1m["rss_window_1m_median_bytes"])
            inrun_delta = inrun_late - inrun_early
            inrun_allowed = max(64 * MIB, int(inrun_early * 0.20))
            assert (
                inrun_delta <= inrun_allowed
            ), f"B4(th={th}) 100k->1M in-run RSS delta {inrun_delta} > {inrun_allowed}"

            cross_early = int(r100k["end_rss_bytes"])
            cross_late = int(r1m["end_rss_bytes"])
            cross_delta = cross_late - cross_early
            cross_allowed = max(64 * MIB, int(cross_early * 0.20))
            assert (
                cross_delta <= cross_allowed
            ), f"B4(th={th}) 100k->1M cross-run RSS delta {cross_delta} > {cross_allowed}"

            steady_growth_checks[f"tradehistory_{th}"] = {
                "inrun_100k_median_rss_bytes": inrun_early,
                "inrun_1m_median_rss_bytes": inrun_late,
                "inrun_delta_bytes": inrun_delta,
                "inrun_allowed_bytes": inrun_allowed,
                "crossrun_100k_end_rss_bytes": cross_early,
                "crossrun_1m_end_rss_bytes": cross_late,
                "crossrun_delta_bytes": cross_delta,
                "crossrun_allowed_bytes": cross_allowed,
            }

        return {
            "profile": "B4",
            "status": "PASS",
            "evidence_mode": datasets[1000000].evidence_mode,
            "datasets": {
                str(q): {
                    "generation_seconds": round(ds.generation_seconds, 4),
                    "file_count": ds.file_count,
                    "total_disk_bytes": ds.total_disk_bytes,
                    "manifest_sha256": ds.manifest_sha256,
                    "calendar_sha256": ds.calendar_sha256,
                }
                for q, ds in datasets.items()
            },
            "runs": runs,
            "steady_growth_100k_to_1m": steady_growth_checks,
            "million_order_reader_verifications": reader_verifications,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B5 Few Orders Massive Partial Fills (200,000 Execution Bits x th=False/True)
# ============================================================================


class _B5PartialFillStrategy(bt.Strategy):
    params = (("leg_units", 100000),)

    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self.buy_submitted: bool = False
        self.buy_completed_notified: bool = False
        self.sell_submitted: bool = False
        self.sell_completed_notified: bool = False
        self.partial_notifs: int = 0
        self.consumed_bits_in_callback: int = 0
        self.peak_rss_bytes: int = 0
        self.peak_retained_exbits: int = 0
        self.peak_retained_trade_history: int = 0
        self.peak_combined_active_details: int = 0
        self.peak_combined_active_detail_bytes: int = 0

    def notify_order(self, order: Any) -> None:
        for _bit in order.executed.iterpending():
            self.consumed_bits_in_callback += 1
        if order.status == bt.Order.Partial:
            self.partial_notifs += 1
        elif order.status == bt.Order.Completed:
            if order.isbuy():
                self.buy_completed_notified = True
            else:
                self.sell_completed_notified = True

    def next(self) -> None:
        step = len(self)
        units = int(self.p.leg_units)
        if not self.buy_submitted:
            self.buy_submitted = True
            self.buy(size=units)
        elif self.buy_completed_notified and not self.sell_submitted:
            self.sell_submitted = True
            self.sell(size=units)

        if step % 1000 == 0:
            self.peak_rss_bytes = max(self.peak_rss_bytes, get_process_tree_rss_bytes(self._proc))
            ex_cnt = 0
            for (
                live_ord
            ) in self.broker._active_orders_by_ref.values():  # pylint: disable=protected-access
                ring = live_ord.executed.exbits
                ex_cnt += int(getattr(ring, "retained_count", len(ring)))
            th_cnt = 0
            for by_k in self._trades.values():  # pylint: disable=protected-access
                for tl in by_k.values():
                    for tr in tl:
                        if tr.status == bt.Trade.Open and tr.historyon:
                            h = tr.history
                            th_cnt += int(getattr(h, "retained_count", 0))
            comb = ex_cnt + th_cnt
            est_bytes = ex_cnt * 320 + th_cnt * 320
            self.peak_retained_exbits = max(self.peak_retained_exbits, ex_cnt)
            self.peak_retained_trade_history = max(self.peak_retained_trade_history, th_cnt)
            self.peak_combined_active_details = max(self.peak_combined_active_details, comb)
            self.peak_combined_active_detail_bytes = max(
                self.peak_combined_active_detail_bytes, est_bytes
            )

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


def _subrun_b5_single(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    csv_path = payload["csv_path"]
    db_path = payload["db_path"]
    leg_units = int(payload["leg_units"])
    tradehistory = bool(payload["tradehistory"])

    cerebro = bt.Cerebro(
        preload=False,
        runonce=False,
        exactbars=1,
        stdstats=False,
        tradehistory=tradehistory,
    )
    cerebro.broker.setcash(100_000_000.0)
    cerebro.broker.set_checksubmit(True)
    cerebro.broker.set_filler(FixedSize(size=1))
    cerebro.broker.setcommission(
        commission=0.01, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    feed = bt.feeds.GenericCSVData(
        dataname=csv_path,
        dtformat="%Y-%m-%d %H:%M:%S",
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        openinterest=6,
    )
    cerebro.adddata(feed, name="B5_FEED")
    cerebro.addstrategy(_B5PartialFillStrategy, leg_units=leg_units)

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))

    total_bits = 2 * leg_units
    expected_cash = 100_000_000.0 - total_bits * 0.01
    final_cash = float(cerebro.broker.get_cash())
    final_pos = float(cerebro.broker.getposition(feed).size)
    db_sizes = sqlite_disk_sizes(db_path)

    with HistoryReader(db_path, run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        orders = list(reader.stream_orders(page_size=100))
        fills_cnt = reader.conn.execute(
            "SELECT COUNT(*) FROM fills WHERE run_id = ?", (cerebro.last_run_id,)
        ).fetchone()[0]
        closed_trades = list(reader.stream_trades(status="Closed", page_size=100))
        th_cnt = reader.conn.execute(
            "SELECT COUNT(*) FROM trade_history WHERE run_id = ?", (cerebro.last_run_id,)
        ).fetchone()[0]

    assert meta.status == RunArchiveStatus.COMPLETED
    assert strat.buy_completed_notified and strat.sell_completed_notified
    assert strat.consumed_bits_in_callback == total_bits
    assert strat.partial_notifs == 2 * (leg_units - 1)
    assert abs(final_pos) <= 1e-9
    cash_ulp_tol = max(1e-4, total_bits * 8e-9)
    assert abs(final_cash - expected_cash) <= cash_ulp_tol
    assert len(orders) == 2
    assert int(fills_cnt) == total_bits
    assert len(closed_trades) == 1
    assert int(th_cnt) == (total_bits if tradehistory else 0)
    assert (
        strat.peak_combined_active_details <= MAX_ACTIVE_DETAIL_ITEMS
    ), f"Active retained detail items {strat.peak_combined_active_details} > 8,192"
    assert strat.peak_combined_active_detail_bytes <= MAX_ACTIVE_DETAIL_BYTES
    assert strat.stop_watermarks["peak_live_notif_clones"] <= MAX_LIVE_NOTIF_CLONES
    assert strat.stop_watermarks["peak_pending_flush_rows"] <= MAX_PENDING_FLUSH_ROWS
    assert strat.stop_watermarks["peak_pending_flush_bytes"] <= MAX_PENDING_FLUSH_BYTES
    assert len(cerebro.broker._active_orders_by_ref) == 0  # pylint: disable=protected-access
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    return {
        "archive_watermarks": strat.stop_watermarks,
        "tradehistory": tradehistory,
        "elapsed_seconds": round(elapsed, 4),
        "execution_bits_total": int(fills_cnt),
        "partial_notifications": strat.partial_notifs,
        "closed_trades": len(closed_trades),
        "trade_history_rows": int(th_cnt),
        "final_cash": round(final_cash, 4),
        "final_position": final_pos,
        "peak_retained_exbits_while_partial": strat.peak_retained_exbits,
        "peak_retained_trade_history_while_open": strat.peak_retained_trade_history,
        "peak_combined_active_detail_items": strat.peak_combined_active_details,
        "peak_combined_active_detail_est_bytes": strat.peak_combined_active_detail_bytes,
        "peak_rss_bytes": peak_rss,
        "sqlite_sizes": db_sizes,
    }


def run_profile_b5(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B5"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        leg_units = 100000
        bundle = generate_single_feed_order_stress_dataset(
            str(pdir / "dataset"),
            profile="B5",
            num_bars=2 * leg_units + 6,
            price=100.0,
            volume=100.0,
        )
        runs: List[Dict[str, Any]] = []
        for th in (False, True):
            db_p = pdir / f"b5_th{int(th)}.sqlite"
            res = invoke_subrun(
                "b5_single",
                {
                    "csv_path": bundle.master_csv_path,
                    "db_path": str(db_p),
                    "leg_units": leg_units,
                    "tradehistory": th,
                },
                timeout_sec=2400,
            )
            runs.append(res)
            if not keep_artifacts:
                for ext in ("", "-wal", "-shm"):
                    fp = Path(f"{db_p}{ext}")
                    if fp.exists():
                        fp.unlink()

        return {
            "profile": "B5",
            "status": "PASS",
            "evidence_mode": bundle.evidence_mode,
            "dataset": {
                "generation_seconds": round(bundle.generation_seconds, 4),
                "file_count": bundle.file_count,
                "total_disk_bytes": bundle.total_disk_bytes,
                "manifest_sha256": bundle.manifest_sha256,
                "calendar_sha256": bundle.calendar_sha256,
            },
            "runs": runs,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# B6 Bracket & OCO Group Rotation (50,000 Orders + 4 Edge Counterexamples)
# ============================================================================


class _B6GroupRotationStrategy(bt.Strategy):
    params = (
        ("bracket_groups", 10000),
        ("oco_groups", 10000),
    )

    def __init__(self) -> None:
        self._proc = psutil.Process(os.getpid())
        self.brackets_submitted: int = 0
        self.ocos_submitted: int = 0
        self.completed_notifs: int = 0
        self.canceled_notifs: int = 0
        self.peak_rss_bytes: int = 0

    def notify_order(self, order: Any) -> None:
        if order.status == bt.Order.Completed:
            self.completed_notifs += 1
        elif order.status == bt.Order.Canceled:
            self.canceled_notifs += 1

    def next(self) -> None:
        step = len(self)
        b_groups = int(self.p.bracket_groups)
        o_groups = int(self.p.oco_groups)
        bracket_end_step = 2 * b_groups

        if step <= bracket_end_step:
            if step % 2 == 1:
                # 3-order bracket on constant price=100:
                # step+1: parent Market Buy fills @100 -> children enter _toactivate
                # step+2: children activate -> Sell Limit @100 fills @100, Sell Stop @90 OCO-cancels
                self.buy_bracket(
                    size=1,
                    exectype=bt.Order.Market,
                    limitprice=100.0,
                    stopprice=90.0,
                )
                self.brackets_submitted += 1
        elif step <= bracket_end_step + o_groups:
            g_idx = step - bracket_end_step - 1
            if g_idx % 2 == 0:
                o1 = self.buy(size=1, exectype=bt.Order.Limit, price=100.0)
                self.buy(size=1, exectype=bt.Order.Limit, price=90.0, oco=o1)
            else:
                o1 = self.sell(size=1, exectype=bt.Order.Limit, price=100.0)
                self.sell(size=1, exectype=bt.Order.Limit, price=110.0, oco=o1)
            self.ocos_submitted += 1

        if step % 2000 == 0:
            self.peak_rss_bytes = max(self.peak_rss_bytes, get_process_tree_rss_bytes(self._proc))

    def stop(self) -> None:
        self.stop_watermarks = capture_stop_watermarks(self)


def _run_b6_edge_counterexamples(root: Path) -> Dict[str, Any]:
    """Verify the 4 B6 edge counterexample small samples required by §9.1."""
    root.mkdir(parents=True, exist_ok=True)
    csv_small = str(root / "edge_feed.csv")
    base_dt = datetime.datetime(2025, 4, 1, 9, 30)
    with open(csv_small, "wb") as fh:
        fh.write(CSV_HEADER_BYTES)
        for i in range(16):
            ts = (base_dt + datetime.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
            fh.write(f"{ts},100.00,101.00,99.00,100.00,50.0,0\n".encode("ascii"))

    # Case 1: Parent canceled unfilled -> bracket children auto-canceled & maps zeroed
    class _ParentCancelStrat(bt.Strategy):
        def __init__(self) -> None:
            self.parent_ord: Any = None

        def next(self) -> None:
            if len(self) == 1:
                self.parent_ord, _, _ = self.buy_bracket(
                    size=1,
                    exectype=bt.Order.Limit,
                    price=80.0,
                    limitprice=110.0,
                    stopprice=70.0,
                )
            elif len(self) == 2 and self.parent_ord is not None:
                self.cancel(self.parent_ord)

    db1 = str(root / "c1.sqlite")
    c1 = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c1.configure_history_policy(HistoryPolicy(db_path=db1))
    c1.adddata(
        bt.feeds.GenericCSVData(
            dataname=csv_small,
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        )
    )
    c1.addstrategy(_ParentCancelStrat)
    c1.run()
    b1 = c1.broker
    assert (
        not b1._pchildren and not b1._toactivate and not b1._ocol and not b1._ocos
    )  # pylint: disable=protected-access
    assert not b1._active_orders_by_ref  # pylint: disable=protected-access

    # Case 2: Parent partial fill then valid-expiry -> group cleanly closed & zeroed
    class _ParentPartialStrat(bt.Strategy):
        def next(self) -> None:
            if len(self) == 1:
                exp_dt = self.data.datetime.datetime(0) + datetime.timedelta(minutes=1)
                self.buy_bracket(
                    size=3,
                    exectype=bt.Order.Limit,
                    price=100.0,
                    valid=exp_dt,
                    limitprice=100.0,
                    stopprice=90.0,
                )
            elif len(self) == 5 and self.position.size > 0:
                self.close()

    db2 = str(root / "c2.sqlite")
    c2 = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c2.broker.set_filler(FixedSize(size=1))
    c2.configure_history_policy(HistoryPolicy(db_path=db2))
    c2.adddata(
        bt.feeds.GenericCSVData(
            dataname=csv_small,
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        )
    )
    c2.addstrategy(_ParentPartialStrat)
    c2.run()
    b2 = c2.broker
    assert (
        not b2._pchildren and not b2._toactivate and not b2._ocol and not b2._ocos
    )  # pylint: disable=protected-access
    assert not b2._active_orders_by_ref  # pylint: disable=protected-access

    # Case 3: OCO same-bar trigger (both limit legs eligible on same bar -> only 1 fills)
    class _SameBarOcoStrat(bt.Strategy):
        def next(self) -> None:
            if len(self) == 1:
                o1 = self.buy(size=1, exectype=bt.Order.Limit, price=100.5)
                self.buy(size=1, exectype=bt.Order.Limit, price=100.2, oco=o1)
            elif len(self) == 3:
                self.close()

    db3 = str(root / "c3.sqlite")
    c3 = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c3.configure_history_policy(HistoryPolicy(db_path=db3))
    c3.adddata(
        bt.feeds.GenericCSVData(
            dataname=csv_small,
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        )
    )
    c3.addstrategy(_SameBarOcoStrat)
    c3.run()
    b3 = c3.broker
    assert abs(float(b3.getposition(c3.datas[0]).size)) <= 1e-9
    assert (
        not b3._ocol and not b3._ocos and not b3._active_orders_by_ref
    )  # pylint: disable=protected-access

    # Case 4: Dynamic feed last_trade_at retirement sweeps open bracket/OCO group cleanly
    dyn_csv = str(root / "dyn_inst.csv")
    with open(dyn_csv, "wb") as fh:
        fh.write(CSV_HEADER_BYTES)
        for i in range(6):
            ts = (base_dt + datetime.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
            fh.write(f"{ts},100.00,101.00,99.00,100.00,50.0,0\n".encode("ascii"))

    meta4 = InstrumentMetadata(
        instrument_id="B6_DYN_GRP",
        symbol="B6_DYN_GRP",
        venue="SYNTH",
        asset_class=AssetClass.STOCK,
        known_at=base_dt,
        effective_at=base_dt,
        activation_at=base_dt,
        order_cutoff_at=base_dt + datetime.timedelta(minutes=4),
        last_trade_at=base_dt + datetime.timedelta(minutes=5),
        source=SourceLocator(layout=SourceLayout.SINGLE_FILE, path=dyn_csv, has_header=True),
    )

    class _CutoffGroupStrat(bt.Strategy):
        def __init__(self) -> None:
            self.placed = False

        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            return {"sma2": _SMA(data.close, period=2)}

        def next(self) -> None:
            if not self.placed and self.active_datas:
                self.placed = True
                d = self.active_datas[0]
                self.buy_bracket(
                    data=d,
                    size=1,
                    exectype=bt.Order.Limit,
                    price=80.0,
                    limitprice=120.0,
                    stopprice=70.0,
                )

    db4 = str(root / "c4.sqlite")
    fac4 = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=1)
    c4 = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c4.configure_history_policy(HistoryPolicy(db_path=db4))
    c4.adddata(
        bt.feeds.GenericCSVData(
            dataname=csv_small,
            dtformat="%Y-%m-%d %H:%M:%S",
            timeframe=bt.TimeFrame.Minutes,
            compression=1,
            openinterest=6,
        ),
        name="MASTER",
    )
    c4.add_dynamic_universe(catalog=InstrumentCatalog([meta4]), feed_factory=fac4)
    c4.addstrategy(_CutoffGroupStrat)
    c4.run()
    b4 = c4.broker
    assert (
        not b4._pchildren and not b4._toactivate and not b4._ocol and not b4._ocos
    )  # pylint: disable=protected-access
    assert not b4._active_orders_by_ref  # pylint: disable=protected-access
    assert fac4.metrics.open_handles == 0

    return {
        "parent_canceled_unfilled": "PASS",
        "parent_partial_then_expired": "PASS",
        "oco_same_bar_single_fill": "PASS",
        "last_trade_at_group_retirement": "PASS",
    }


def _subrun_b6(payload: Dict[str, Any]) -> Dict[str, Any]:
    proc = psutil.Process(os.getpid())
    csv_path = payload["csv_path"]
    db_path = payload["db_path"]
    b_groups = int(payload["bracket_groups"])
    o_groups = int(payload["oco_groups"])
    total_orders = 3 * b_groups + 2 * o_groups

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(100_000_000.0)
    cerebro.broker.set_checksubmit(True)
    cerebro.broker.setcommission(
        commission=0.01, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True, mult=1.0
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=db_path))
    feed = bt.feeds.GenericCSVData(
        dataname=csv_path,
        dtformat="%Y-%m-%d %H:%M:%S",
        timeframe=bt.TimeFrame.Minutes,
        compression=1,
        openinterest=6,
    )
    cerebro.adddata(feed, name="B6_FEED")
    cerebro.addstrategy(
        _B6GroupRotationStrategy,
        bracket_groups=b_groups,
        oco_groups=o_groups,
    )

    t0 = time.perf_counter()
    strat = cerebro.run()[0]
    elapsed = time.perf_counter() - t0
    peak_rss = max(strat.peak_rss_bytes, get_process_tree_rss_bytes(proc))

    broker = cerebro.broker
    final_pos = float(broker.getposition(feed).size)
    residuals = {
        "pchildren": len(broker._pchildren),  # pylint: disable=protected-access
        "toactivate": len(broker._toactivate),  # pylint: disable=protected-access
        "ocol": len(broker._ocol),  # pylint: disable=protected-access
        "ocos": len(broker._ocos),  # pylint: disable=protected-access
        "active_orders_by_ref": len(
            broker._active_orders_by_ref  # pylint: disable=protected-access
        ),
        "fee_correction_trades": len(strat.__dict__.get("_fee_correction_trades") or {}),
    }
    db_sizes = sqlite_disk_sizes(db_path)

    with HistoryReader(db_path, run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        parent_linked_cnt = reader.conn.execute(
            "SELECT COUNT(DISTINCT order_ref) FROM order_events "
            "WHERE run_id = ? AND parent_ref IS NOT NULL",
            (cerebro.last_run_id,),
        ).fetchone()[0]
        oco_linked_cnt = reader.conn.execute(
            "SELECT COUNT(DISTINCT order_ref) FROM order_events "
            "WHERE run_id = ? AND oco_leader_ref IS NOT NULL",
            (cerebro.last_run_id,),
        ).fetchone()[0]
        distinct_orders = reader.conn.execute(
            "SELECT COUNT(DISTINCT order_ref) FROM order_events WHERE run_id = ?",
            (cerebro.last_run_id,),
        ).fetchone()[0]

    assert meta.status == RunArchiveStatus.COMPLETED
    assert strat.brackets_submitted == b_groups
    assert strat.ocos_submitted == o_groups
    assert int(distinct_orders) == total_orders
    assert strat.completed_notifs == 2 * b_groups + o_groups
    assert strat.canceled_notifs == b_groups + o_groups
    assert int(parent_linked_cnt) == 2 * b_groups
    assert int(oco_linked_cnt) >= o_groups
    assert abs(final_pos) <= 1e-9
    assert all(v == 0 for v in residuals.values()), f"Non-zero B6 residuals: {residuals}"
    assert strat.stop_watermarks["peak_live_notif_clones"] <= MAX_LIVE_NOTIF_CLONES
    assert strat.stop_watermarks["peak_pending_flush_rows"] <= MAX_PENDING_FLUSH_ROWS
    assert strat.stop_watermarks["peak_pending_flush_bytes"] <= MAX_PENDING_FLUSH_BYTES
    assert peak_rss <= MAX_PEAK_RSS_BYTES

    edge_res = _run_b6_edge_counterexamples(Path(payload["edge_dir"]))

    return {
        "archive_watermarks": strat.stop_watermarks,
        "elapsed_seconds": round(elapsed, 4),
        "total_orders": int(distinct_orders),
        "bracket_groups": b_groups,
        "oco_groups": o_groups,
        "completed_orders": strat.completed_notifs,
        "canceled_orders": strat.canceled_notifs,
        "archived_parent_linked_children": int(parent_linked_cnt),
        "archived_oco_linked_orders": int(oco_linked_cnt),
        "final_position": final_pos,
        "post_run_residuals": residuals,
        "edge_counterexamples": edge_res,
        "peak_rss_bytes": peak_rss,
        "sqlite_sizes": db_sizes,
    }


def run_profile_b6(workdir: Path, keep_artifacts: bool) -> Dict[str, Any]:
    pdir = workdir / "B6"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        b_groups = 10000
        o_groups = 10000
        num_bars = 2 * b_groups + o_groups + 8
        bundle = generate_single_feed_order_stress_dataset(
            str(pdir / "dataset"),
            profile="B6",
            num_bars=num_bars,
            price=100.0,
            volume=100.0,
        )
        run_metrics = invoke_subrun(
            "b6_run",
            {
                "csv_path": bundle.master_csv_path,
                "db_path": str(pdir / "b6_archive.sqlite"),
                "edge_dir": str(pdir / "edges"),
                "bracket_groups": b_groups,
                "oco_groups": o_groups,
            },
            timeout_sec=1800,
        )
        return {
            "profile": "B6",
            "status": "PASS",
            "evidence_mode": bundle.evidence_mode,
            "dataset": {
                "generation_seconds": round(bundle.generation_seconds, 4),
                "file_count": bundle.file_count,
                "total_disk_bytes": bundle.total_disk_bytes,
                "manifest_sha256": bundle.manifest_sha256,
                "calendar_sha256": bundle.calendar_sha256,
            },
            "metrics": run_metrics,
        }
    finally:
        if not keep_artifacts and pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)


# ============================================================================
# CLI Dispatcher
# ============================================================================

SUBRUN_HANDLERS = {
    "b0_positive": _subrun_b0_positive,
    "b0_negative": _subrun_b0_negative,
    "b1_catalog_footprint": _subrun_b1_catalog_footprint,
    "b1_single": _subrun_b1_single,
    "b1_single_file_handles": _subrun_b1_single_file_handles,
    "b2_catalog_tracemalloc": _subrun_b2_catalog_tracemalloc,
    "b2_run": _subrun_b2,
    "b3_run": _subrun_b3,
    "b4_single": _subrun_b4_single,
    "b4_verify_1m_reader": _subrun_b4_verify_1m_reader,
    "b5_single": _subrun_b5_single,
    "b6_run": _subrun_b6,
}

PROFILE_RUNNERS = {
    "B0": run_profile_b0,
    "B1": run_profile_b1,
    "B2": run_profile_b2,
    "B3": run_profile_b3,
    "B4": run_profile_b4,
    "B5": run_profile_b5,
    "B6": run_profile_b6,
}


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Iteration 52 Dynamic Data Lifecycle & Order History Benchmark Suite (B0..B6)"
    )
    parser.add_argument(
        "--profile",
        default="ALL",
        choices=["B0", "B1", "B2", "B3", "B4", "B5", "B6", "ALL"],
        help="Benchmark profile to execute",
    )
    parser.add_argument(
        "--workdir",
        default="/tmp/bt_iter52_bench",
        help="Temporary directory for offline datasets and SQLite WAL files",
    )
    parser.add_argument(
        "--output-json",
        default="",
        help="Optional output path for structured JSON telemetry report",
    )
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help="Retain generated CSV and SQLite artifacts under --workdir after completion",
    )
    parser.add_argument("--subrun", default="", help=argparse.SUPPRESS)
    parser.add_argument("--subrun-payload", default="", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.subrun:
        handler = SUBRUN_HANDLERS[args.subrun]
        payload = json.loads(args.subrun_payload)
        out = handler(payload)
        print(json.dumps(out, sort_keys=True))
        return 0

    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    selected = (
        ["B0", "B1", "B2", "B3", "B4", "B5", "B6"] if args.profile == "ALL" else [args.profile]
    )

    env_fp = collect_environment_fingerprint()
    started_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    t_all = time.perf_counter()
    results: Dict[str, Any] = {}

    for prof in selected:
        print(f"[iter52-bench] Starting profile {prof} ...", flush=True)
        tp0 = time.perf_counter()
        res = PROFILE_RUNNERS[prof](workdir, bool(args.keep_artifacts))
        res["wall_seconds_total"] = round(time.perf_counter() - tp0, 4)
        results[prof] = res
        print(
            f"[iter52-bench] Completed profile {prof}: status={res['status']} "
            f"in {res['wall_seconds_total']:.2f}s",
            flush=True,
        )

    report = {
        "suite": "iteration52_dynamic_data_and_order_history_benchmark",
        "started_at_utc": started_utc,
        "completed_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "total_wall_seconds": round(time.perf_counter() - t_all, 4),
        "environment": env_fp,
        "profiles": results,
    }

    if args.output_json:
        out_path = Path(args.output_json).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        print(f"[iter52-bench] Wrote report JSON to {out_path}", flush=True)
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
