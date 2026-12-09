"""Offline streaming dataset generators for Iteration 52 scale profiles B0-B6."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    OptionType,
    SettlementEvent,
    SourceLayout,
    SourceLocator,
    compute_file_sha256,
)

CSV_HEADER_BYTES = b"datetime,open,high,low,close,volume,openinterest\n"


@dataclass(frozen=True, slots=True)
class GeneratedDatasetBundle:
    """Immutable manifest and handles returned by offline B0-B6 dataset generation."""

    profile: str
    output_dir: str
    master_csv_path: str
    manifest_path: str
    manifest_sha256: str
    calendar_sha256: str
    evidence_mode: str
    file_count: int
    total_disk_bytes: int
    generation_seconds: float
    catalog: Optional[InstrumentCatalog] = None
    settlement_events: Tuple[SettlementEvent, ...] = ()


def generate_weekday_sessions(
    start_date: datetime.date, end_date: datetime.date
) -> Tuple[datetime.date, ...]:
    """Return sorted weekday dates (Monday..Friday) in [start_date, end_date]."""
    days: List[datetime.date] = []
    cur = start_date
    one_day = datetime.timedelta(days=1)
    while cur <= end_date:
        if cur.weekday() < 5:
            days.append(cur)
        cur += one_day
    return tuple(days)


def write_constant_streaming_csv(
    path: str,
    *,
    num_bars: int,
    start_dt: datetime.datetime = datetime.datetime(2020, 1, 2, 9, 30),
    step: datetime.timedelta = datetime.timedelta(minutes=1),
    price: float = 100.0,
    volume: float = 100.0,
) -> Tuple[int, str]:
    """Stream num_bars constant-price bars directly to disk in 64 KiB buffered writes."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    digest = hashlib.sha256()
    total_bytes = 0
    cur_dt = start_dt
    buf = bytearray()
    buf.extend(CSV_HEADER_BYTES)
    price_str = f"{price:.2f},{price:.2f},{price:.2f},{price:.2f},{volume:.1f},0\n"

    with open(path, "wb") as fh:
        for _ in range(num_bars):
            line_bytes = f"{cur_dt.strftime('%Y-%m-%d %H:%M:%S')},{price_str}".encode("ascii")
            buf.extend(line_bytes)
            if len(buf) >= 65536:
                fh.write(buf)
                digest.update(buf)
                total_bytes += len(buf)
                buf.clear()
            cur_dt += step
        if buf:
            fh.write(buf)
            digest.update(buf)
            total_bytes += len(buf)
            buf.clear()
    return total_bytes, digest.hexdigest()


def generate_b0_smoke_dataset(
    output_dir: str,
    *,
    num_instruments: int = 100,
    concurrent_active: int = 10,
    bars_per_instrument: int = 10,
) -> GeneratedDatasetBundle:
    """Generate B0 smoke dataset (100 contracts, peak 10 active, 1 file per contract)."""
    t0 = time.perf_counter()
    root = Path(output_dir)
    inst_dir = root / "instruments"
    inst_dir.mkdir(parents=True, exist_ok=True)

    total_sessions = (num_instruments // concurrent_active) * bars_per_instrument + 10
    sessions = generate_weekday_sessions(
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2) + datetime.timedelta(days=total_sessions * 2),
    )[:total_sessions]

    master_path = str(root / "master_clock.csv")
    total_bytes = 0
    with open(master_path, "wb") as mfh:
        mfh.write(CSV_HEADER_BYTES)
        total_bytes += len(CSV_HEADER_BYTES)
        for idx, d in enumerate(sessions):
            p = 100.0 + (idx % 25) * 0.5
            row = f"{d.isoformat()},{p:.2f},{p+1.0:.2f},{p-1.0:.2f},{p:.2f},10000,0\n".encode(
                "ascii"
            )
            mfh.write(row)
            total_bytes += len(row)

    metas: List[InstrumentMetadata] = []
    settlements: List[SettlementEvent] = []
    file_count = 1
    batch_size = max(1, concurrent_active // 2)
    step_sessions = max(1, bars_per_instrument // 2)

    for idx in range(num_instruments):
        cohort = idx // batch_size
        start_idx = min(cohort * step_sessions, len(sessions) - bars_per_instrument - 1)
        end_idx = start_idx + bars_per_instrument - 1
        act_date = sessions[start_idx]
        cutoff_date = sessions[end_idx - 1]
        last_date = sessions[end_idx]

        is_option = idx % 5 == 0
        inst_id = f"B0_{'OPT' if is_option else 'STK'}_{idx:05d}"
        fpath = str(inst_dir / f"{inst_id}.csv")
        with open(fpath, "wb") as fh:
            fh.write(CSV_HEADER_BYTES)
            total_bytes += len(CSV_HEADER_BYTES)
            for b_i, s_idx in enumerate(range(start_idx, end_idx + 1)):
                if idx % 7 == 3 and b_i == bars_per_instrument // 2:
                    continue
                d = sessions[s_idx]
                px = 10.0 + (idx % 11) + b_i * 0.25
                row = f"{d.isoformat()},{px:.2f},{px+0.5:.2f},{px-0.5:.2f},{px:.2f},500,0\n".encode(
                    "ascii"
                )
                fh.write(row)
                total_bytes += len(row)
        file_count += 1

        opt_type = (
            (OptionType.CALL if (idx // 5) % 2 == 0 else OptionType.PUT) if is_option else None
        )
        strike = 100.0 if is_option else 0.0
        mult = 10.0 if is_option else 1.0
        metas.append(
            InstrumentMetadata(
                instrument_id=inst_id,
                symbol=inst_id,
                venue="SYNTH",
                asset_class=AssetClass.OPTION if is_option else AssetClass.STOCK,
                known_at=act_date,
                effective_at=act_date,
                activation_at=act_date,
                order_cutoff_at=cutoff_date,
                last_trade_at=last_date,
                expiry_at=last_date if is_option else None,
                underlying_id="MASTER" if is_option else "",
                expiry_ym=last_date.strftime("%Y%m") if is_option else "",
                option_type=opt_type,
                strike=strike,
                multiplier=mult,
                settlement_rule="cash_intrinsic" if is_option else "none",
                source=SourceLocator(
                    layout=SourceLayout.SINGLE_FILE,
                    path=fpath,
                    has_header=True,
                ),
            )
        )
        if is_option:
            settlements.append(
                SettlementEvent(
                    instrument_id=inst_id,
                    at=last_date,
                    underlying_settlement_price=104.0 if opt_type == OptionType.CALL else 96.0,
                    settle_commission_per_contract=0.5,
                )
            )

    cal_sha = hashlib.sha256(",".join(d.isoformat() for d in sessions).encode("ascii")).hexdigest()
    manifest = {
        "profile": "B0",
        "evidence_mode": "expected_rule_derived",
        "num_instruments": num_instruments,
        "sessions": len(sessions),
        "calendar_sha256": cal_sha,
        "master_sha256": compute_file_sha256(master_path),
        "file_count": file_count,
        "total_disk_bytes": total_bytes,
    }
    manifest_path = str(root / "manifest.json")
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    Path(manifest_path).write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    return GeneratedDatasetBundle(
        profile="B0",
        output_dir=str(root),
        master_csv_path=master_path,
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha,
        calendar_sha256=cal_sha,
        evidence_mode="expected_rule_derived",
        file_count=file_count + 1,
        total_disk_bytes=total_bytes + len(manifest_bytes),
        generation_seconds=time.perf_counter() - t0,
        catalog=InstrumentCatalog(metas),
        settlement_events=tuple(settlements),
    )


def generate_b1_catalog_scaling_dataset(  # pylint: disable=too-many-locals
    output_dir: str,
    *,
    catalog_sizes: Tuple[int, ...] = (1000, 10000, 100000),
    active_count: int = 1000,
    warmup_bars: int = 100,
    measured_bars: int = 1000,
) -> Dict[int, GeneratedDatasetBundle]:
    """Generate B1 steady-state dataset (1,000 active contracts + dormant N up to 100k)."""
    t0 = time.perf_counter()
    root = Path(output_dir)
    shard_dir = root / "shards"
    shard_dir.mkdir(parents=True, exist_ok=True)

    total_bars = warmup_bars + measured_bars + 4
    start_dt = datetime.datetime(2025, 1, 2, 9, 30)
    timestamps = [start_dt + datetime.timedelta(minutes=i) for i in range(total_bars)]
    future_dt = timestamps[-1] + datetime.timedelta(days=365)

    master_path = str(root / "master_clock.csv")
    total_bytes = 0
    with open(master_path, "wb") as mfh:
        mfh.write(CSV_HEADER_BYTES)
        total_bytes += len(CSV_HEADER_BYTES)
        for idx, ts in enumerate(timestamps):
            p = 100.0 + (idx % 30) * 0.1
            line = (
                f"{ts.strftime('%Y-%m-%d %H:%M:%S')},{p:.2f},{p+0.5:.2f},"
                f"{p-0.5:.2f},{p:.2f},1000,0\n"
            ).encode("ascii")
            mfh.write(line)
            total_bytes += len(line)

    active_metas: List[InstrumentMetadata] = []
    contracts_per_shard = 100
    num_shards = (active_count + contracts_per_shard - 1) // contracts_per_shard
    file_count = 1
    for s_idx in range(num_shards):
        shard_path = str(shard_dir / f"active_shard_{s_idx:03d}.csv")
        file_count += 1
        offset = 0
        with open(shard_path, "wb") as sfh:
            lo_c = s_idx * contracts_per_shard
            hi_c = min(active_count, lo_c + contracts_per_shard)
            for c_idx in range(lo_c, hi_c):
                start_byte = offset
                chunk = bytearray()
                for b_idx, ts in enumerate(timestamps):
                    px = 50.0 + (c_idx % 20) + (b_idx % 15) * 0.1
                    chunk.extend(
                        (
                            f"{ts.strftime('%Y-%m-%d %H:%M:%S')},{px:.2f},{px+0.2:.2f},"
                            f"{px-0.2:.2f},{px:.2f},100,0\n"
                        ).encode("ascii")
                    )
                sfh.write(chunk)
                offset += len(chunk)
                total_bytes += len(chunk)
                inst_id = f"B1_ACT_{c_idx:06d}"
                active_metas.append(
                    InstrumentMetadata(
                        instrument_id=inst_id,
                        symbol=inst_id,
                        venue="SYNTH",
                        asset_class=AssetClass.STOCK,
                        known_at=timestamps[0],
                        effective_at=timestamps[0],
                        activation_at=timestamps[0],
                        source=SourceLocator(
                            layout=SourceLayout.SHARD_BYTE_RANGE,
                            path=shard_path,
                            byte_start=start_byte,
                            byte_end=offset,
                            has_header=False,
                        ),
                    )
                )

    dormant_shard = str(shard_dir / "dormant_placeholder.csv")
    cal_sha = hashlib.sha256(
        f"B1:{total_bars}:{timestamps[0].isoformat()}".encode("ascii")
    ).hexdigest()
    master_sha = compute_file_sha256(master_path)

    bundles: Dict[int, GeneratedDatasetBundle] = {}
    for target_n in catalog_sizes:
        if target_n < active_count:
            raise ValueError(f"catalog_size {target_n} < active_count {active_count}")
        metas = list(active_metas)
        for d_idx in range(active_count, target_n):
            inst_id = f"B1_REG_{d_idx:06d}"
            metas.append(
                InstrumentMetadata(
                    instrument_id=inst_id,
                    symbol=inst_id,
                    venue="SYNTH",
                    asset_class=AssetClass.OPTION,
                    known_at=future_dt,
                    effective_at=future_dt,
                    activation_at=future_dt,
                    order_cutoff_at=future_dt + datetime.timedelta(days=10),
                    last_trade_at=future_dt + datetime.timedelta(days=10),
                    expiry_at=future_dt + datetime.timedelta(days=10),
                    underlying_id="MASTER",
                    expiry_ym="202612",
                    option_type=OptionType.CALL if d_idx % 2 == 0 else OptionType.PUT,
                    strike=100.0 + (d_idx % 50),
                    multiplier=10.0,
                    source=SourceLocator(
                        layout=SourceLayout.SHARD_BYTE_RANGE,
                        path=dormant_shard,
                        byte_start=0,
                        byte_end=0,
                        has_header=False,
                    ),
                )
            )
        manifest_path = str(root / f"manifest_N{target_n}.json")
        manifest_payload = {
            "profile": f"B1_N{target_n}",
            "evidence_mode": "expected_rule_derived",
            "catalog_size": target_n,
            "active_count": active_count,
            "warmup_bars": warmup_bars,
            "measured_bars": measured_bars,
            "calendar_sha256": cal_sha,
            "master_sha256": master_sha,
        }
        mbytes = json.dumps(manifest_payload, indent=2, sort_keys=True).encode("utf-8")
        Path(manifest_path).write_bytes(mbytes)
        bundles[target_n] = GeneratedDatasetBundle(
            profile=f"B1_N{target_n}",
            output_dir=str(root),
            master_csv_path=master_path,
            manifest_path=manifest_path,
            manifest_sha256=hashlib.sha256(mbytes).hexdigest(),
            calendar_sha256=cal_sha,
            evidence_mode="expected_rule_derived",
            file_count=file_count + 1,
            total_disk_bytes=total_bytes + len(mbytes),
            generation_seconds=time.perf_counter() - t0,
            catalog=InstrumentCatalog(metas),
        )
    return bundles


def generate_b2_ten_year_daily_dataset(  # pylint: disable=too-many-locals
    output_dir: str,
    *,
    listing_sessions: int = 2500,
    listings_per_session: int = 40,
    bars_per_contract: int = 25,
    shards_bucket_sessions: int = 50,
    cash_settled_option_count: int = 120,
) -> GeneratedDatasetBundle:
    """Generate B2 10-year synthetic weekday dataset (2,608 sessions, 100k contracts)."""
    t0 = time.perf_counter()
    root = Path(output_dir)
    shard_dir = root / "shards"
    single_dir = root / "single_subset"
    shard_dir.mkdir(parents=True, exist_ok=True)
    single_dir.mkdir(parents=True, exist_ok=True)

    sessions = generate_weekday_sessions(datetime.date(2016, 1, 4), datetime.date(2025, 12, 31))
    if listing_sessions == 2500 and len(sessions) != 2608:
        raise RuntimeError(f"Expected 2,608 weekday sessions in 2016..2025, got {len(sessions)}")

    date_strs = [d.isoformat() for d in sessions]
    master_path = str(root / "master_clock.csv")
    total_bytes = 0
    with open(master_path, "wb") as mfh:
        mfh.write(CSV_HEADER_BYTES)
        total_bytes += len(CSV_HEADER_BYTES)
        for idx, d_str in enumerate(date_strs):
            px = 100.0 + (idx % 40) * 0.5
            row = f"{d_str},{px:.2f},{px+1.0:.2f},{px-1.0:.2f},{px:.2f},50000,0\n".encode("ascii")
            mfh.write(row)
            total_bytes += len(row)

    metas: List[InstrumentMetadata] = []
    settlements: List[SettlementEvent] = []
    file_count = 1
    total_contracts = listing_sessions * listings_per_session
    option_step = max(1, total_contracts // max(1, cash_settled_option_count))

    current_shard_idx = -1
    shard_fh = None
    shard_path = ""
    shard_offset = 0

    try:
        for s_idx in range(listing_sessions):
            bucket_idx = s_idx // shards_bucket_sessions
            if bucket_idx != current_shard_idx:
                if shard_fh is not None:
                    shard_fh.close()
                current_shard_idx = bucket_idx
                shard_path = str(shard_dir / f"b2_shard_{bucket_idx:03d}.csv")
                # pylint: disable=consider-using-with
                shard_fh = open(shard_path, "wb")
                shard_offset = 0
                file_count += 1

            assert shard_fh is not None
            act_date = sessions[s_idx]
            end_s_idx = s_idx + bars_per_contract - 1
            cutoff_date = sessions[end_s_idx - 1]
            last_date = sessions[end_s_idx]

            for l_idx in range(listings_per_session):
                c_num = s_idx * listings_per_session + l_idx
                is_opt = (c_num % option_step == 0) and (
                    len(settlements) < cash_settled_option_count
                )
                inst_id = f"B2_{'OPT' if is_opt else 'FUT'}_{c_num:06d}"

                bar_buf = bytearray()
                for b_off in range(bars_per_contract):
                    px = 20.0 + (l_idx % 15) + b_off * 0.2
                    bar_buf.extend(
                        (
                            f"{date_strs[s_idx + b_off]},{px:.2f},{px+0.5:.2f},"
                            f"{px-0.5:.2f},{px:.2f},200,0\n"
                        ).encode("ascii")
                    )

                if c_num < 40:
                    sf_path = str(single_dir / f"{inst_id}.csv")
                    with open(sf_path, "wb") as sffh:
                        sffh.write(CSV_HEADER_BYTES)
                        sffh.write(bar_buf)
                    total_bytes += len(CSV_HEADER_BYTES) + len(bar_buf)
                    file_count += 1
                    locator = SourceLocator(
                        layout=SourceLayout.SINGLE_FILE,
                        path=sf_path,
                        has_header=True,
                    )
                else:
                    start_b = shard_offset
                    shard_fh.write(bar_buf)
                    shard_offset += len(bar_buf)
                    total_bytes += len(bar_buf)
                    locator = SourceLocator(
                        layout=SourceLayout.SHARD_BYTE_RANGE,
                        path=shard_path,
                        byte_start=start_b,
                        byte_end=shard_offset,
                        has_header=False,
                    )

                opt_type = (
                    (OptionType.CALL if len(settlements) % 2 == 0 else OptionType.PUT)
                    if is_opt
                    else None
                )
                metas.append(
                    InstrumentMetadata(
                        instrument_id=inst_id,
                        symbol=inst_id,
                        venue="SYNTH",
                        asset_class=AssetClass.OPTION if is_opt else AssetClass.FUTURES,
                        known_at=act_date,
                        effective_at=act_date,
                        activation_at=act_date,
                        order_cutoff_at=cutoff_date,
                        last_trade_at=last_date,
                        expiry_at=last_date,
                        underlying_id="MASTER",
                        expiry_ym=last_date.strftime("%Y%m"),
                        option_type=opt_type,
                        strike=100.0 if is_opt else 0.0,
                        multiplier=10.0 if is_opt else 1.0,
                        settlement_rule="cash_intrinsic" if is_opt else "none",
                        source=locator,
                    )
                )
                if is_opt:
                    settlements.append(
                        SettlementEvent(
                            instrument_id=inst_id,
                            at=last_date,
                            underlying_settlement_price=(
                                105.0 if opt_type == OptionType.CALL else 95.0
                            ),
                            settle_commission_per_contract=0.5,
                        )
                    )
    finally:
        if shard_fh is not None:
            shard_fh.close()

    cal_sha = hashlib.sha256(",".join(date_strs).encode("ascii")).hexdigest()
    manifest_payload: Dict[str, Any] = {
        "profile": "B2",
        "evidence_mode": "expected_rule_derived",
        "sessions_total": len(sessions),
        "listing_sessions": listing_sessions,
        "listings_per_session": listings_per_session,
        "bars_per_contract": bars_per_contract,
        "tail_idle_sessions": len(sessions) - (listing_sessions + bars_per_contract - 1),
        "total_contracts": total_contracts,
        "total_contract_bars": total_contracts * bars_per_contract,
        "cash_settled_options": len(settlements),
        "calendar_sha256": cal_sha,
        "master_sha256": compute_file_sha256(master_path),
    }
    manifest_path = str(root / "manifest.json")
    mbytes = json.dumps(manifest_payload, indent=2, sort_keys=True).encode("utf-8")
    Path(manifest_path).write_bytes(mbytes)

    return GeneratedDatasetBundle(
        profile="B2",
        output_dir=str(root),
        master_csv_path=master_path,
        manifest_path=manifest_path,
        manifest_sha256=hashlib.sha256(mbytes).hexdigest(),
        calendar_sha256=cal_sha,
        evidence_mode="expected_rule_derived",
        file_count=file_count + 1,
        total_disk_bytes=total_bytes + len(mbytes),
        generation_seconds=time.perf_counter() - t0,
        catalog=InstrumentCatalog(metas),
        settlement_events=tuple(settlements),
    )


def generate_b3_minute_stress_dataset(  # pylint: disable=too-many-locals
    output_dir: str,
    *,
    trading_days: int = 20,
    minutes_per_day: int = 240,
    listing_days: int = 16,
    listings_per_day: int = 200,
    duration_days: int = 5,
) -> GeneratedDatasetBundle:
    """Generate B3 minute stress dataset (20 days x 240 min, 3,200 contracts, 3,840,000 bars)."""
    t0 = time.perf_counter()
    root = Path(output_dir)
    shard_dir = root / "shards"
    shard_dir.mkdir(parents=True, exist_ok=True)

    days = generate_weekday_sessions(
        datetime.date(2025, 3, 3),
        datetime.date(2025, 3, 3) + datetime.timedelta(days=trading_days * 2 + 10),
    )[:trading_days]

    day_ts_strs: List[List[str]] = []
    day_dts: List[List[datetime.datetime]] = []
    for d in days:
        base_dt = datetime.datetime(d.year, d.month, d.day, 9, 30)
        dts = [base_dt + datetime.timedelta(minutes=m) for m in range(minutes_per_day)]
        day_dts.append(dts)
        day_ts_strs.append([dt.strftime("%Y-%m-%d %H:%M:%S") for dt in dts])

    master_path = str(root / "master_clock.csv")
    total_bytes = 0
    with open(master_path, "wb") as mfh:
        mfh.write(CSV_HEADER_BYTES)
        total_bytes += len(CSV_HEADER_BYTES)
        for d_idx, ts_list in enumerate(day_ts_strs):
            buf = bytearray()
            for m_idx, ts_str in enumerate(ts_list):
                px = 100.0 + d_idx * 0.2 + (m_idx % 20) * 0.05
                buf.extend(
                    f"{ts_str},{px:.2f},{px+0.2:.2f},{px-0.2:.2f},{px:.2f},1000,0\n".encode("ascii")
                )
            mfh.write(buf)
            total_bytes += len(buf)

        with open(master_path, "ab") as mfh_tail:
            # Final session-close master boundary so Day-20 post-close 13:29:30 cohort retires cleanly
            end_close_ts = (day_dts[-1][-1] + datetime.timedelta(minutes=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            tail_row = f"{end_close_ts},104.00,104.20,103.80,104.00,1000,0\n".encode("ascii")
            mfh_tail.write(tail_row)
            total_bytes += len(tail_row)

    metas: List[InstrumentMetadata] = []
    file_count = 1
    half_cohort = max(1, listings_per_day // 2)
    for d_idx in range(listing_days):
        shard_path = str(shard_dir / f"b3_day_{d_idx:02d}.csv")
        file_count += 1
        offset = 0
        act_dt = day_dts[d_idx][0]
        end_day_idx = d_idx + duration_days - 1
        cutoff_dt_a = day_dts[end_day_idx][-2]
        last_dt_a = day_dts[end_day_idx][-1]
        post_close_dt_b = day_dts[end_day_idx][-1] + datetime.timedelta(seconds=30)

        cohort_ts: List[str] = []
        for sub_d in range(d_idx, end_day_idx + 1):
            cohort_ts.extend(day_ts_strs[sub_d])

        with open(shard_path, "wb") as sfh:
            for l_idx in range(listings_per_day):
                c_num = d_idx * listings_per_day + l_idx
                inst_id = f"B3_MIN_{c_num:05d}"
                start_b = offset
                px_base = 30.0 + (l_idx % 25) * 0.5
                buf = bytearray()
                for b_idx, ts_str in enumerate(cohort_ts):
                    px = px_base + (b_idx % 12) * 0.05
                    buf.extend(
                        f"{ts_str},{px:.2f},{px+0.1:.2f},{px-0.1:.2f},{px:.2f},50,0\n".encode(
                            "ascii"
                        )
                    )
                sfh.write(buf)
                offset += len(buf)
                total_bytes += len(buf)
                if l_idx < half_cohort:
                    eff_cutoff = cutoff_dt_a
                    eff_last = last_dt_a
                else:
                    eff_cutoff = post_close_dt_b
                    eff_last = post_close_dt_b
                metas.append(
                    InstrumentMetadata(
                        instrument_id=inst_id,
                        symbol=inst_id,
                        venue="SYNTH",
                        asset_class=AssetClass.FUTURES,
                        known_at=act_dt,
                        effective_at=act_dt,
                        activation_at=act_dt,
                        order_cutoff_at=eff_cutoff,
                        last_trade_at=eff_last,
                        expiry_at=eff_last,
                        source=SourceLocator(
                            layout=SourceLayout.SHARD_BYTE_RANGE,
                            path=shard_path,
                            byte_start=start_b,
                            byte_end=offset,
                            has_header=False,
                        ),
                    )
                )

    cal_sha = hashlib.sha256(",".join(d.isoformat() for d in days).encode("ascii")).hexdigest()
    manifest_payload = {
        "profile": "B3",
        "evidence_mode": "expected_rule_derived",
        "trading_days": trading_days,
        "minutes_per_day": minutes_per_day,
        "total_contracts": len(metas),
        "total_contract_bars": len(metas) * duration_days * minutes_per_day,
        "calendar_sha256": cal_sha,
        "master_sha256": compute_file_sha256(master_path),
    }
    manifest_path = str(root / "manifest.json")
    mbytes = json.dumps(manifest_payload, indent=2, sort_keys=True).encode("utf-8")
    Path(manifest_path).write_bytes(mbytes)

    return GeneratedDatasetBundle(
        profile="B3",
        output_dir=str(root),
        master_csv_path=master_path,
        manifest_path=manifest_path,
        manifest_sha256=hashlib.sha256(mbytes).hexdigest(),
        calendar_sha256=cal_sha,
        evidence_mode="expected_rule_derived",
        file_count=file_count + 1,
        total_disk_bytes=total_bytes + len(mbytes),
        generation_seconds=time.perf_counter() - t0,
        catalog=InstrumentCatalog(metas),
    )


def generate_single_feed_order_stress_dataset(
    output_dir: str,
    *,
    profile: str,
    num_bars: int,
    price: float = 100.0,
    volume: float = 100.0,
) -> GeneratedDatasetBundle:
    """Generate streaming CSV file for B4 (10k..1M orders), B5 (200k bits), or B6 (50k groups)."""
    t0 = time.perf_counter()
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    csv_path = str(root / f"{profile.lower()}_feed.csv")
    written_bytes, csv_sha = write_constant_streaming_csv(
        csv_path, num_bars=num_bars, price=price, volume=volume
    )
    cal_sha = hashlib.sha256(f"{profile}:{num_bars}".encode("ascii")).hexdigest()
    manifest_payload = {
        "profile": profile,
        "evidence_mode": "expected_rule_derived",
        "num_bars": num_bars,
        "price": price,
        "volume": volume,
        "feed_sha256": csv_sha,
        "calendar_sha256": cal_sha,
    }
    manifest_path = str(root / f"manifest_{profile}.json")
    mbytes = json.dumps(manifest_payload, indent=2, sort_keys=True).encode("utf-8")
    Path(manifest_path).write_bytes(mbytes)
    return GeneratedDatasetBundle(
        profile="B4" if profile == "B4" else profile,
        output_dir=str(root),
        master_csv_path=csv_path,
        manifest_path=manifest_path,
        manifest_sha256=hashlib.sha256(mbytes).hexdigest(),
        calendar_sha256=cal_sha,
        evidence_mode="expected_rule_derived",
        file_count=2,
        total_disk_bytes=written_bytes + len(mbytes),
        generation_seconds=time.perf_counter() - t0,
    )
