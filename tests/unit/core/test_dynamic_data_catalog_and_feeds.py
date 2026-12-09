"""Iteration 52 R1 tests: compact InstrumentCatalog, calendars, lazy feeds, and dataset gen."""

from __future__ import annotations

import datetime
import gc
import random
import resource
import sys
import tracemalloc
from pathlib import Path

import pytest

from backtrader.errors import DataSourceCorruptionError, DynamicDataLifecycleError
from backtrader.feeds import (
    EVENT_KIND_ACTIVATE,
    EVENT_KIND_LAST_TRADE,
    EVENT_KIND_ORDER_CUTOFF,
    ActiveInstrumentIndex,
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    OptionType,
    SessionTradingDayResolver,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
    TermsAmendment,
)
from scripts.iteration52_dataset_gen import (
    generate_b0_smoke_dataset,
    generate_b2_ten_year_daily_dataset,
    generate_weekday_sessions,
)


def _current_rss_bytes() -> int:
    try:
        import psutil

        return int(psutil.Process().memory_info().rss)
    except ImportError:
        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return int(usage)
        return int(usage) * 1024


class TestAC5203CatalogDualViewCalendarAndMemory:
    """AC52-03: Metadata validation, dual-view known_at/effective_at, night session, and <=128 MiB 100k budget."""

    def test_dual_view_known_at_and_terms_amendment_effective_at(self) -> None:
        meta_stock = InstrumentMetadata(
            instrument_id="STK_600519",
            symbol="600519",
            venue="SSE",
            asset_class=AssetClass.STOCK,
            known_at=datetime.datetime(2024, 1, 5),
            effective_at=datetime.datetime(2024, 1, 8),
            activation_at=datetime.datetime(2024, 1, 10),
            multiplier=1.0,
        )
        amend = TermsAmendment(
            instrument_id="STK_600519",
            known_at=datetime.datetime(2024, 2, 1),
            effective_at=datetime.datetime(2024, 2, 15),
            multiplier=2.0,
            order_cutoff_at=datetime.datetime(2024, 6, 20),
            last_trade_at=datetime.datetime(2024, 6, 21),
        )
        cat = InstrumentCatalog([meta_stock], amendments=[amend])

        # Before known_at: indistinguishable from non-existent ID
        t_before = datetime.datetime(2024, 1, 4)
        assert cat.is_known_at("STK_600519", t_before) is False
        assert cat.is_known_at("NON_EXISTENT", t_before) is False
        assert cat.get_visible_metadata("STK_600519", t_before) is None
        assert cat.get_visible_metadata("NON_EXISTENT", t_before) is None

        # After known_at, before amendment effective_at: amendment does NOT overwrite active terms
        t_announced = datetime.datetime(2024, 2, 10)
        vis_pre_amend = cat.get_visible_metadata("STK_600519", t_announced)
        assert vis_pre_amend is not None
        assert vis_pre_amend.multiplier == 1.0
        assert vis_pre_amend.order_cutoff_at is None

        # At/after amendment effective_at: amended terms become active
        t_effective = datetime.datetime(2024, 2, 15)
        vis_post_amend = cat.get_visible_metadata("STK_600519", t_effective)
        assert vis_post_amend is not None
        assert vis_post_amend.multiplier == 2.0
        assert vis_post_amend.order_cutoff_at is not None
        assert cat.full_scan_count == 0

    def test_exchange_session_calendar_night_session_cross_midnight(self) -> None:
        """Friday night 21:15+08:00 and Saturday 01:15+08:00 map to Monday trading_day."""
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
                source_id="shfe_rules_v1",
                source_urls=(rule_url,),
                version="1.0",
                available_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc),
                retrieved_at=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc),
                rules_manifest_sha256="a" * 64,
            )
            # Friday 2024-05-10 21:00 -> Saturday 2024-05-11 02:30 belongs to Monday 2024-05-13
            w_night = SessionWindow(
                session_id="night",
                session_date=datetime.date(2024, 5, 10),
                start=datetime.datetime(2024, 5, 10, 21, 0, tzinfo=cn_tz),
                end=datetime.datetime(2024, 5, 11, 2, 30, tzinfo=cn_tz),
                source_id="shfe_rules_v1",
            )
            w_day = SessionWindow(
                session_id="day",
                session_date=datetime.date(2024, 5, 13),
                start=datetime.datetime(2024, 5, 13, 9, 0, tzinfo=cn_tz),
                end=datetime.datetime(2024, 5, 13, 15, 0, tzinfo=cn_tz),
                source_id="shfe_rules_v1",
            )
            cal = ExchangeSessionCalendar(
                exchange_id="SHFE",
                calendar_source_id="shfe_rules_v1",
                coverage_start=datetime.date(2024, 5, 10),
                coverage_through=datetime.date(2024, 5, 13),
                trading_days=(datetime.date(2024, 5, 10), datetime.date(2024, 5, 13)),
                product_universe=(prod,),
                product_days=(
                    ProductTradingDaySessions(
                        product=prod,
                        trading_day=datetime.date(2024, 5, 13),
                        source_id="shfe_rules_v1",
                        windows=(w_night, w_day),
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
                def __init__(self, s: datetime.datetime, e: datetime.datetime) -> None:
                    self.start = s
                    self.end = e

            class _Row:
                product = _Prod()
                trading_day = datetime.date(2024, 5, 13)
                windows = (
                    _Win(
                        datetime.datetime(2024, 5, 10, 21, 0, tzinfo=cn_tz),
                        datetime.datetime(2024, 5, 11, 2, 30, tzinfo=cn_tz),
                    ),
                    _Win(
                        datetime.datetime(2024, 5, 13, 9, 0, tzinfo=cn_tz),
                        datetime.datetime(2024, 5, 13, 15, 0, tzinfo=cn_tz),
                    ),
                )

            class _Cal:
                evidence_mode = "expected_rule_derived"
                product_days = (_Row(),)

            cal = _Cal()  # type: ignore[assignment]

        resolver = SessionTradingDayResolver(cal)
        assert resolver.evidence_mode == "expected_rule_derived"

        meta = InstrumentMetadata(
            instrument_id="AU2406",
            symbol="AU",
            venue="SHFE",
            asset_class=AssetClass.FUTURES,
            known_at=datetime.datetime(2024, 5, 1, tzinfo=cn_tz),
            effective_at=datetime.datetime(2024, 5, 1, tzinfo=cn_tz),
            activation_at=datetime.datetime(2024, 5, 10, 21, 0, tzinfo=cn_tz),
            underlying_id="AU",
            calendar_id="SHFE_AU",
        )
        cat = InstrumentCatalog([meta], calendars={"SHFE_AU": resolver})

        fri_night = datetime.datetime(2024, 5, 10, 21, 15, tzinfo=cn_tz)
        sat_early = datetime.datetime(2024, 5, 11, 1, 15, tzinfo=cn_tz)
        mon_morning = datetime.datetime(2024, 5, 13, 10, 0, tzinfo=cn_tz)
        assert cat.resolve_trading_day("AU2406", fri_night) == datetime.date(2024, 5, 13)
        assert cat.resolve_trading_day("AU2406", sat_early) == datetime.date(2024, 5, 13)
        assert cat.resolve_trading_day("AU2406", mon_morning) == datetime.date(2024, 5, 13)

        sun_noon = datetime.datetime(2024, 5, 12, 12, 0, tzinfo=cn_tz)
        with pytest.raises(DynamicDataLifecycleError):
            cat.resolve_trading_day("AU2406", sun_noon, strict=True)

    def test_100k_catalog_and_static_event_index_within_128_mib_budget(self) -> None:
        """Build 100,000-contract catalog (300,000 events) and verify <= 128 MiB resident budget."""
        base_dt = datetime.datetime(2016, 1, 4)

        def _gen_100k():
            for i in range(100_000):
                day_off = i // 40
                act = base_dt + datetime.timedelta(days=day_off)
                cut = act + datetime.timedelta(days=24)
                last = act + datetime.timedelta(days=25)
                shard_path = f"/tmp/b2_shard_{day_off // 50:03d}.csv"
                yield InstrumentMetadata(
                    instrument_id=f"OPT_100K_{i:06d}",
                    symbol=f"OPT{i:06d}",
                    venue="CFFEX",
                    asset_class=AssetClass.OPTION,
                    known_at=act,
                    effective_at=act,
                    activation_at=act,
                    order_cutoff_at=cut,
                    last_trade_at=last,
                    expiry_at=last,
                    underlying_id="IF300",
                    expiry_ym=last.strftime("%Y%m"),
                    option_type=OptionType.CALL if i % 2 == 0 else OptionType.PUT,
                    strike=3500.0 + (i % 40) * 50.0,
                    multiplier=100.0,
                    source=SourceLocator(
                        layout=SourceLayout.SHARD_BYTE_RANGE,
                        path=shard_path,
                        byte_start=(i % 2000) * 1024,
                        byte_end=((i % 2000) + 1) * 1024,
                        has_header=False,
                    ),
                )

        gc.collect()
        rss_before = _current_rss_bytes()
        catalog = InstrumentCatalog(_gen_100k())
        gc.collect()
        rss_after = _current_rss_bytes()

        del catalog
        gc.collect()
        tracemalloc.start()
        try:
            catalog = InstrumentCatalog(_gen_100k())
            gc.collect()
            current_traced, _peak_traced = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert len(catalog) == 100_000
        assert catalog.event_count == 300_000
        budget_bytes = 128 * 1024 * 1024
        rss_delta = max(0, rss_after - rss_before)
        assert current_traced <= budget_bytes, f"tracemalloc {current_traced} > 128 MiB"
        assert rss_delta <= budget_bytes, f"RSS delta {rss_delta} > 128 MiB"

        cursor = catalog.new_event_cursor()
        first_dt = cursor.peek_next_dt()
        assert first_dt is not None
        due = cursor.pop_due_events(first_dt)
        assert len(due) == 40
        assert all(ev.kind == EVENT_KIND_ACTIVATE for ev in due)


class TestAC5204AndAC5205LazyStreamingFeedsAndSourceStates:
    """AC52-04 & AC52-05: Zero pre-activation work, lazy single/shard streaming, and source error modes."""

    def test_zero_work_when_registered_and_lazy_single_and_sharded_reads(
        self, tmp_path: Path
    ) -> None:
        sf_path = tmp_path / "single_01.csv"
        sf_path.write_text(
            "datetime,open,high,low,close,volume,openinterest\n"
            "2024-01-02,10.0,11.0,9.5,10.5,100,0\n"
            "2024-01-03,10.5,12.0,10.0,11.5,200,0\n",
            encoding="utf-8",
        )

        shard_metas: list[InstrumentMetadata] = []
        for s_idx in range(4):
            sp = tmp_path / f"shard_{s_idx}.csv"
            offset = 0
            chunks: list[bytes] = []
            for c_idx in range(3):
                inst_id = f"SHARD_{s_idx}_{c_idx}"
                rows_bytes = (
                    f"2024-01-02,{20+c_idx:.1f},{21+c_idx:.1f},{19+c_idx:.1f},{20.5+c_idx:.1f},50,0\n"
                    f"2024-01-03,{21+c_idx:.1f},{22+c_idx:.1f},{20+c_idx:.1f},{21.5+c_idx:.1f},60,0\n"
                ).encode("ascii")
                start_b = offset
                offset += len(rows_bytes)
                chunks.append(rows_bytes)
                shard_metas.append(
                    InstrumentMetadata(
                        instrument_id=inst_id,
                        symbol=inst_id,
                        venue="SYNTH",
                        asset_class=AssetClass.FUTURES,
                        known_at=datetime.date(2024, 1, 2),
                        effective_at=datetime.date(2024, 1, 2),
                        activation_at=datetime.date(2024, 1, 2),
                        source=SourceLocator(
                            layout=SourceLayout.SHARD_BYTE_RANGE,
                            path=str(sp),
                            byte_start=start_b,
                            byte_end=offset,
                            has_header=False,
                        ),
                    )
                )
            sp.write_bytes(b"".join(chunks))

        single_meta = InstrumentMetadata(
            instrument_id="SINGLE_01",
            symbol="S01",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(
                layout=SourceLayout.SINGLE_FILE,
                path=str(sf_path),
                has_header=True,
            ),
        )
        dormant_meta = InstrumentMetadata(
            instrument_id="DORMANT_NEVER_OPENED",
            symbol="DORM",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2025, 1, 1),
            effective_at=datetime.date(2025, 1, 1),
            activation_at=datetime.date(2025, 1, 1),
            source=SourceLocator(
                layout=SourceLayout.SINGLE_FILE,
                path=str(tmp_path / "does_not_even_exist_yet.csv"),
                has_header=True,
            ),
        )

        cat = InstrumentCatalog([single_meta, dormant_meta, *shard_metas])
        factory = StreamingCSVFeedFactory(max_open_shard_handles=2, shard_block_bytes=512)

        # REGISTERED state: zero factory calls, zero file opens, zero bytes read!
        assert len(cat) == 14
        assert factory.metrics.factory_calls == 0
        assert factory.metrics.file_opens == 0
        assert factory.metrics.bytes_read == 0

        sf_feed = factory(single_meta)
        assert factory.metrics.factory_calls == 1
        assert factory.metrics.file_opens == 0
        sf_feed._start()
        assert factory.metrics.file_opens == 1
        assert sf_feed.load() is True
        assert sf_feed.close[0] == pytest.approx(10.5)
        assert sf_feed.load() is True
        assert sf_feed.close[0] == pytest.approx(11.5)
        assert sf_feed.load() is False
        assert sf_feed.source_eof is True
        assert sf_feed.source_state == "EOF"
        assert factory.metrics.open_handles == 0

        shard_feeds = [factory(m) for m in shard_metas]
        for f in shard_feeds:
            f._start()
        assert factory.shard_pool.open_handle_count <= 2
        for idx, f in enumerate(shard_feeds):
            c_idx = idx % 3
            assert f.load() is True
            assert f.close[0] == pytest.approx(20.5 + c_idx)
            assert f.load() is True
            assert f.close[0] == pytest.approx(21.5 + c_idx)
            assert f.load() is False
            assert f.source_eof is True

        factory.close_all()
        assert factory.metrics.open_handles == 0

    def test_misaligned_byte_offset_and_second_feed_open_failure_cleanup(
        self, tmp_path: Path
    ) -> None:
        good_path = tmp_path / "good.csv"
        good_path.write_text(
            "datetime,open,high,low,close,volume,openinterest\n"
            "2024-01-02,10,11,9,10,100,0\n"
            "2024-01-03,10,11,9,10,100,0\n",
            encoding="utf-8",
        )
        m_good = InstrumentMetadata(
            instrument_id="GOOD_1",
            symbol="G1",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(SourceLayout.SINGLE_FILE, str(good_path), has_header=True),
        )
        m_bad_offset = InstrumentMetadata(
            instrument_id="BAD_SHARD",
            symbol="BS",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(
                SourceLayout.SHARD_BYTE_RANGE,
                str(good_path),
                byte_start=5,
                byte_end=30,
                has_header=False,
            ),
        )
        m_missing = InstrumentMetadata(
            instrument_id="MISSING_2",
            symbol="M2",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(
                SourceLayout.SINGLE_FILE, str(tmp_path / "missing.csv"), has_header=True
            ),
        )

        factory = StreamingCSVFeedFactory()
        f1 = factory(m_good)
        f1._start()
        assert factory.metrics.open_handles == 1

        f_misaligned = factory(m_bad_offset)
        with pytest.raises(DataSourceCorruptionError, match="misaligned"):
            f_misaligned._start()

        f_missing = factory(m_missing)
        with pytest.raises(DataSourceCorruptionError, match="Cannot open"):
            f_missing._start()

        factory.close_all()
        assert factory.metrics.open_handles == 0

    @pytest.mark.parametrize(
        "csv_body,match_pattern",
        [
            ("2024-01-02,10,11,9,NaN,100,0\n", "Non-finite"),
            ("2024-01-02,10,8,9,10,100,0\n", "Inconsistent OHLC"),
            ("2024-01-02,10,11\n", "Expected 6..8 CSV columns"),
            (
                "2024-01-03,10,11,9,10,100,0\n2024-01-02,10,11,9,10,100,0\n",
                "Out-of-order bar timestamp",
            ),
            (
                "2024-01-02,10,11,9,10,100,0\n2024-01-02,11,12,10,11,100,0\n",
                "Duplicate bar timestamp",
            ),
        ],
    )
    def test_corrupted_out_of_order_and_duplicate_records_rejected(
        self, tmp_path: Path, csv_body: str, match_pattern: str
    ) -> None:
        p = tmp_path / "bad.csv"
        p.write_text(
            "datetime,open,high,low,close,volume,openinterest\n" + csv_body,
            encoding="utf-8",
        )
        meta = InstrumentMetadata(
            instrument_id="BAD_DATA",
            symbol="BD",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(SourceLayout.SINGLE_FILE, str(p), has_header=True),
        )
        factory = StreamingCSVFeedFactory()
        feed = factory(meta)
        feed._start()
        try:
            with pytest.raises(DataSourceCorruptionError, match=match_pattern):
                while feed.load():
                    pass
        finally:
            factory.close_all()
        assert factory.metrics.open_handles == 0

    def test_suspended_row_vs_gap_vs_eof_distinguished(self, tmp_path: Path) -> None:
        p = tmp_path / "susp.csv"
        p.write_text(
            "datetime,open,high,low,close,volume,openinterest,suspended\n"
            "2024-01-02,10,11,9,10,100,0,0\n"
            "2024-01-03,0,0,0,0,0,0,1\n"
            "2024-01-05,12,13,11,12,150,0,0\n",
            encoding="utf-8",
        )
        meta = InstrumentMetadata(
            instrument_id="SUSP_01",
            symbol="S01",
            venue="SYNTH",
            asset_class=AssetClass.STOCK,
            known_at=datetime.date(2024, 1, 2),
            effective_at=datetime.date(2024, 1, 2),
            activation_at=datetime.date(2024, 1, 2),
            source=SourceLocator(SourceLayout.SINGLE_FILE, str(p), has_header=True),
        )
        factory = StreamingCSVFeedFactory()
        feed = factory(meta)
        feed._start()
        assert feed.load() is True
        assert feed.close[0] == pytest.approx(10.0)

        next_dt = feed.peek_next_dt()
        assert next_dt is not None
        assert feed.source_state == "SUSPENDED"
        assert feed.last_suspended_dt is not None
        assert feed.source_eof is False

        assert feed.load() is True
        assert feed.close[0] == pytest.approx(12.0)
        assert feed.source_state == "ACTIVE_BAR"
        assert feed.load() is False
        assert feed.source_eof is True
        assert feed.source_state == "EOF"
        factory.close_all()


class TestAC5206ActiveOptionChainIndexAndDatasetGenerators:
    """AC52-06: Ordered option-chain active queries, zero scans, and permutation invariance."""

    def test_option_chain_ordered_buckets_and_input_permutation_invariance(self) -> None:
        metas = [
            InstrumentMetadata(
                instrument_id=f"IO2406-{otype}-{int(strike)}",
                symbol=f"IO2406{otype}{int(strike)}",
                venue="CFFEX",
                asset_class=AssetClass.OPTION,
                known_at=datetime.date(2024, 1, 2),
                effective_at=datetime.date(2024, 1, 2),
                activation_at=datetime.date(2024, 1, 3),
                order_cutoff_at=datetime.date(2024, 6, 20),
                last_trade_at=datetime.date(2024, 6, 21),
                expiry_at=datetime.date(2024, 6, 21),
                underlying_id="IF300",
                expiry_ym="202406",
                option_type=otype,
                strike=strike,
                multiplier=100.0,
            )
            for otype in ("C", "P")
            for strike in (4200.0, 3800.0, 4000.0, 3900.0, 4100.0)
        ]

        shuffled = list(metas)
        random.Random(42).shuffle(shuffled)

        cat_a = InstrumentCatalog(metas)
        cat_b = InstrumentCatalog(shuffled)

        events_a = cat_a.new_event_cursor().pop_due_events(float("inf"))
        events_b = cat_b.new_event_cursor().pop_due_events(float("inf"))
        assert [(e.at, e.kind, e.instrument_id) for e in events_a] == [
            (e.at, e.kind, e.instrument_id) for e in events_b
        ]
        assert {e.kind for e in events_a} == {
            EVENT_KIND_ACTIVATE,
            EVENT_KIND_ORDER_CUTOFF,
            EVENT_KIND_LAST_TRADE,
        }

        idx_a = ActiveInstrumentIndex()
        idx_b = ActiveInstrumentIndex()
        for m in metas:
            idx_a.add_active(m, {"id": m.instrument_id, "strike": m.strike})
        for m in shuffled:
            idx_b.add_active(m, {"id": m.instrument_id, "strike": m.strike})

        assert [d["id"] for d in idx_a.get_active_datas_tuple()] == [
            d["id"] for d in idx_b.get_active_datas_tuple()
        ]

        calls_slice_a = idx_a.select_active_data(
            asset_class="option",
            underlying="IF300",
            expiry_ym="202406",
            option_type="C",
            strike_min=3900.0,
            strike_max=4100.0,
        )
        calls_slice_b = idx_b.select_active_data(
            asset_class="option",
            underlying="IF300",
            expiry_ym="202406",
            option_type="C",
            strike_min=3900.0,
            strike_max=4100.0,
        )
        assert [d["strike"] for d in calls_slice_a] == [3900.0, 4000.0, 4100.0]
        assert calls_slice_a == calls_slice_b
        assert cat_a.full_scan_count == 0 and cat_b.full_scan_count == 0

    def test_offline_dataset_generator_b0_and_b2_session_calendar(self, tmp_path: Path) -> None:
        sessions_10y = generate_weekday_sessions(
            datetime.date(2016, 1, 4), datetime.date(2025, 12, 31)
        )
        assert len(sessions_10y) == 2608

        b0 = generate_b0_smoke_dataset(str(tmp_path / "b0"))
        assert b0.evidence_mode == "expected_rule_derived"
        assert b0.catalog is not None and len(b0.catalog) == 100
        assert len(b0.settlement_events) == 20
        assert Path(b0.master_csv_path).is_file()

        b2_mini = generate_b2_ten_year_daily_dataset(
            str(tmp_path / "b2_mini"),
            listing_sessions=10,
            listings_per_session=10,
            bars_per_contract=5,
            cash_settled_option_count=10,
        )
        assert b2_mini.catalog is not None and len(b2_mini.catalog) == 100
        assert len(b2_mini.settlement_events) == 10
        assert b2_mini.evidence_mode == "expected_rule_derived"
