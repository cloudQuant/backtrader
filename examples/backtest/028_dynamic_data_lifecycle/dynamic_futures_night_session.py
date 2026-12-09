#!/usr/bin/env python
"""Example 2 (AC52-21): Dynamic Futures Rollover with Night-Session Calendar Resolution.

Demonstrates:
  - Cross-midnight Friday night session (21:15+08:00 -> Saturday 01:15+08:00) mapped
    to Monday's ``trading_day`` via ``ExchangeSessionCalendar`` & ``SessionTradingDayResolver``
  - Continuous contract rollover from front-month ``AU2605`` to next-month ``AU2606``
  - Sharded byte-range streaming reads (``SourceLayout.SHARD_BYTE_RANGE``)
  - Strict order cutoff & terminal close before archival

Usage:
    python examples/backtest/028_dynamic_data_lifecycle/dynamic_futures_night_session.py
"""

from __future__ import annotations

import datetime
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd

import backtrader as bt
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    InstrumentStatus,
    RetirementPolicy,
    SessionTradingDayResolver,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
)
from backtrader.history_archive import HistoryPolicy, HistoryReader


def _build_shfe_night_session_resolver() -> SessionTradingDayResolver:
    """Build an expected-rule-derived night-session calendar mapping Fri night -> Mon."""
    cn_tz = datetime.timezone(datetime.timedelta(hours=8))
    try:
        from bt_api_calendar.futures_selection import ProductKey

        from backtrader.futures.calendar import (
            ExchangeSessionCalendar,
            ExpectedRuleEvidence,
            ProductTradingDaySessions,
            SessionWindow,
        )

        prod = ProductKey(exchange_id="SHFE", product_id="AU")
        rule_url = "https" + "://example.org/session-rules"
        src = ExpectedRuleEvidence(
            source_id="shfe_au_rules_v1",
            source_urls=(rule_url,),
            version="1.0",
            available_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            retrieved_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            rules_manifest_sha256="b" * 64,
        )
        # Trading day 2026-05-08 (Fri day): 09:00..15:00
        w_fri_day = SessionWindow(
            session_id="day",
            session_date=datetime.date(2026, 5, 8),
            start=datetime.datetime(2026, 5, 8, 9, 0, tzinfo=cn_tz),
            end=datetime.datetime(2026, 5, 8, 15, 0, tzinfo=cn_tz),
            source_id="shfe_au_rules_v1",
        )
        # Trading day 2026-05-11 (Mon): Fri night 21:00 -> Sat 02:30 + Mon day 09:00..15:00
        w_fri_night = SessionWindow(
            session_id="night",
            session_date=datetime.date(2026, 5, 8),
            start=datetime.datetime(2026, 5, 8, 21, 0, tzinfo=cn_tz),
            end=datetime.datetime(2026, 5, 9, 2, 30, tzinfo=cn_tz),
            source_id="shfe_au_rules_v1",
        )
        w_mon_day = SessionWindow(
            session_id="day",
            session_date=datetime.date(2026, 5, 11),
            start=datetime.datetime(2026, 5, 11, 9, 0, tzinfo=cn_tz),
            end=datetime.datetime(2026, 5, 11, 15, 0, tzinfo=cn_tz),
            source_id="shfe_au_rules_v1",
        )
        w_tue_day = SessionWindow(
            session_id="day",
            session_date=datetime.date(2026, 5, 12),
            start=datetime.datetime(2026, 5, 12, 9, 0, tzinfo=cn_tz),
            end=datetime.datetime(2026, 5, 12, 15, 0, tzinfo=cn_tz),
            source_id="shfe_au_rules_v1",
        )
        cal = ExchangeSessionCalendar(
            exchange_id="SHFE",
            calendar_source_id="shfe_au_rules_v1",
            coverage_start=datetime.date(2026, 5, 8),
            coverage_through=datetime.date(2026, 5, 12),
            trading_days=(
                datetime.date(2026, 5, 8),
                datetime.date(2026, 5, 11),
                datetime.date(2026, 5, 12),
            ),
            product_universe=(prod,),
            product_days=(
                ProductTradingDaySessions(
                    product=prod,
                    trading_day=datetime.date(2026, 5, 8),
                    source_id="shfe_au_rules_v1",
                    windows=(w_fri_day,),
                ),
                ProductTradingDaySessions(
                    product=prod,
                    trading_day=datetime.date(2026, 5, 11),
                    source_id="shfe_au_rules_v1",
                    windows=(w_fri_night, w_mon_day),
                ),
                ProductTradingDaySessions(
                    product=prod,
                    trading_day=datetime.date(2026, 5, 12),
                    source_id="shfe_au_rules_v1",
                    windows=(w_tue_day,),
                ),
            ),
            sources=(src,),
            complete=True,
            evidence_mode="expected_rule_derived",
        )
    except ImportError:

        class _Prod:
            product_id = "AU"

        class _Win:
            def __init__(self, start: datetime.datetime, end: datetime.datetime) -> None:
                self.start = start
                self.end = end

        class _DayRow:
            def __init__(self, trading_day: datetime.date, windows: Tuple[_Win, ...]) -> None:
                self.product = _Prod()
                self.trading_day = trading_day
                self.windows = windows

        class _FallbackCal:
            evidence_mode = "expected_rule_derived"
            product_days = (
                _DayRow(
                    datetime.date(2026, 5, 8),
                    (
                        _Win(
                            datetime.datetime(2026, 5, 8, 9, 0, tzinfo=cn_tz),
                            datetime.datetime(2026, 5, 8, 15, 0, tzinfo=cn_tz),
                        ),
                    ),
                ),
                _DayRow(
                    datetime.date(2026, 5, 11),
                    (
                        _Win(
                            datetime.datetime(2026, 5, 8, 21, 0, tzinfo=cn_tz),
                            datetime.datetime(2026, 5, 9, 2, 30, tzinfo=cn_tz),
                        ),
                        _Win(
                            datetime.datetime(2026, 5, 11, 9, 0, tzinfo=cn_tz),
                            datetime.datetime(2026, 5, 11, 15, 0, tzinfo=cn_tz),
                        ),
                    ),
                ),
                _DayRow(
                    datetime.date(2026, 5, 12),
                    (
                        _Win(
                            datetime.datetime(2026, 5, 12, 9, 0, tzinfo=cn_tz),
                            datetime.datetime(2026, 5, 12, 15, 0, tzinfo=cn_tz),
                        ),
                    ),
                ),
            )

        cal = _FallbackCal()  # type: ignore[assignment]

    return SessionTradingDayResolver(cal)


class FuturesNightRolloverStrategy(bt.Strategy):
    """Roll a long gold futures position from AU2605 to AU2606 across night sessions."""

    params = (("catalog", None),)

    def __init__(self) -> None:
        self.resolved_trading_days: List[Tuple[str, datetime.date]] = []
        self.rolled = False

    def next(self) -> None:
        bar_dt = self.datas[0].datetime.datetime(0)
        cn_tz = datetime.timezone(datetime.timedelta(hours=8))
        aware_dt = bar_dt.replace(tzinfo=cn_tz)
        catalog = self.p.catalog

        if catalog is not None:
            for dyn in self.active_datas:
                t_day = catalog.resolve_trading_day(dyn.instrument_id, aware_dt)
                if t_day is not None:
                    self.resolved_trading_days.append((dyn.instrument_id, t_day))

        front = self.get_active_data("AU2605")
        nxt = self.get_active_data("AU2606")
        if front is not None and not self.rolled and self.getposition(front).size == 0:
            self.buy_instrument("AU2605", size=1)
        elif not self.rolled and nxt is not None and front is None:
            # AU2605 entered DRAINING at cutoff (bars_ts[3]) -> close front & open next month
            self.rolled = True
            self.close_instrument("AU2605")
            self.buy_instrument("AU2606", size=1)
        elif self.rolled and (
            (nxt is not None and len(self) >= 5)
            or self.get_dynamic_data_status("AU2606") == InstrumentStatus.DRAINING
        ):
            self.close_instrument("AU2606")


def run_futures_night_session_example(workdir: Path) -> Dict[str, Any]:
    """Run the cross-midnight futures night-session rollover example."""
    workdir.mkdir(parents=True, exist_ok=True)
    # Naive wall-clock timestamps in Asia/Shanghai (+08:00)
    bars_ts = [
        datetime.datetime(2026, 5, 8, 14, 0),  # Fri afternoon -> trading_day 2026-05-08
        datetime.datetime(2026, 5, 8, 21, 15),  # Fri night -> trading_day 2026-05-11
        datetime.datetime(2026, 5, 9, 1, 15),  # Sat early morning -> trading_day 2026-05-11
        datetime.datetime(2026, 5, 11, 10, 0),  # Mon morning -> trading_day 2026-05-11
        datetime.datetime(2026, 5, 11, 14, 30),  # Mon afternoon -> trading_day 2026-05-11
        datetime.datetime(2026, 5, 12, 10, 0),  # Tue morning -> trading_day 2026-05-12
    ]

    master_df = pd.DataFrame(
        [
            {
                "datetime": ts,
                "open": 550.0 + idx,
                "high": 551.0 + idx,
                "low": 549.0 + idx,
                "close": 550.5 + idx,
                "volume": 10000.0,
                "openinterest": 5000.0,
            }
            for idx, ts in enumerate(bars_ts)
        ]
    ).set_index("datetime")

    # Write a single shard CSV containing byte-ranged blocks for AU2605 and AU2606
    shard_path = workdir / "shfe_au_shard.csv"
    au2605_rows = "".join(
        f"{ts.strftime('%Y-%m-%d %H:%M:%S')},{550 + i:.1f},{552 + i:.1f},"
        f"{549 + i:.1f},{551 + i:.1f},2000,1000\n"
        for i, ts in enumerate(bars_ts[:5])
    ).encode("ascii")
    au2606_rows = "".join(
        f"{ts.strftime('%Y-%m-%d %H:%M:%S')},{554 + i:.1f},{556 + i:.1f},"
        f"{553 + i:.1f},{555 + i:.1f},3000,1500\n"
        for i, ts in enumerate(bars_ts[2:])
    ).encode("ascii")
    shard_path.write_bytes(au2605_rows + au2606_rows)

    resolver = _build_shfe_night_session_resolver()
    catalog = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="AU2605",
                symbol="AU",
                venue="SHFE",
                asset_class=AssetClass.FUTURES,
                underlying_id="AU",
                calendar_id="SHFE_AU",
                timezone="Asia/Shanghai",
                known_at=bars_ts[0],
                effective_at=bars_ts[0],
                activation_at=bars_ts[0],
                order_cutoff_at=bars_ts[3],
                last_trade_at=bars_ts[4],
                source=SourceLocator(
                    layout=SourceLayout.SHARD_BYTE_RANGE,
                    path=str(shard_path),
                    byte_start=0,
                    byte_end=len(au2605_rows),
                    has_header=False,
                ),
            ),
            InstrumentMetadata(
                instrument_id="AU2606",
                symbol="AU",
                venue="SHFE",
                asset_class=AssetClass.FUTURES,
                underlying_id="AU",
                calendar_id="SHFE_AU",
                timezone="Asia/Shanghai",
                known_at=bars_ts[1],
                effective_at=bars_ts[2],
                activation_at=bars_ts[2],
                order_cutoff_at=bars_ts[4],
                last_trade_at=bars_ts[5],
                source=SourceLocator(
                    layout=SourceLayout.SHARD_BYTE_RANGE,
                    path=str(shard_path),
                    byte_start=len(au2605_rows),
                    byte_end=len(au2605_rows) + len(au2606_rows),
                    has_header=False,
                ),
            ),
        ],
        calendars={"SHFE_AU": resolver},
    )

    db_path = workdir / "futures_night.sqlite"
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(500_000.0)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
    cerebro.adddata(
        bt.feeds.PandasData(dataname=master_df, timeframe=bt.TimeFrame.Minutes, compression=15),
        name="AU_INDEX",
    )
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=15),
        retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
    )
    cerebro.addstrategy(FuturesNightRolloverStrategy, catalog=catalog)
    strat = cerebro.run()[0]

    cn_tz = datetime.timezone(datetime.timedelta(hours=8))
    fri_night_td = catalog.resolve_trading_day(
        "AU2605", datetime.datetime(2026, 5, 8, 21, 15, tzinfo=cn_tz)
    )
    sat_early_td = catalog.resolve_trading_day(
        "AU2605", datetime.datetime(2026, 5, 9, 1, 15, tzinfo=cn_tz)
    )

    with HistoryReader(str(db_path), run_id=cerebro.last_run_id) as reader:
        orders = reader.iter_orders(page_size=50).items
        data_events = reader.iter_data_events(page_size=50).items

    return {
        "evidence_mode": resolver.evidence_mode,
        "fri_night_trading_day": fri_night_td,
        "sat_early_trading_day": sat_early_td,
        "rolled": strat.rolled,
        "orders_count": len(orders),
        "archived_events": sum(1 for e in data_events if e.to_state == "ARCHIVED"),
        "final_value": float(cerebro.broker.getvalue()),
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bt_iter52_futures_") as tmp:
        summary = run_futures_night_session_example(Path(tmp))
        print("Dynamic Futures Night-Session Summary:", summary)


if __name__ == "__main__":
    main()
