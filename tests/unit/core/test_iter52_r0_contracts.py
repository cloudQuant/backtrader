"""Iteration 52 R0 contract probes, preflight capability matrix, and baseline reproduction."""

from __future__ import annotations

import datetime
import decimal
import io
import sqlite3
import weakref
from pathlib import Path

import pandas as pd
import pytest

import backtrader as bt
from backtrader.account_book import bind_account_book
from backtrader.commissions import BacktestOptionCommInfo
from backtrader.errors import (
    DynamicModeConfigurationError,
    InactiveInstrumentError,
    MissingMasterClockError,
    UnknownInstrumentError,
    UnsupportedAnalyzerError,
)
from backtrader.feeds import (
    BENCHMARK_PROFILE_BUDGETS,
    AssetClass,
    InstrumentMetadata,
    InstrumentStatus,
    OptionType,
    RetirementPolicy,
    SettlementEvent,
    SourceLayout,
    SourceLocator,
    compute_option_calibration_reference,
)
from backtrader.history_archive import (
    HistoryCursorError,
    HistoryPolicy,
    compute_filter_sha256,
    configure_sqlite_connection,
    decode_cursor_token,
    decode_order_info_json,
    encode_cursor_token,
    encode_order_info_json,
    initialize_archive_schema,
)


def _make_fixed_pandas_feed(
    num_bars: int = 10, price: float = 100.0
) -> tuple[bt.feeds.PandasData, pd.DataFrame]:
    base = datetime.datetime(2024, 1, 2)
    rows = []
    for idx in range(num_bars):
        dt = base + datetime.timedelta(days=idx)
        rows.append(
            {
                "datetime": dt,
                "open": price + idx * 0.1,
                "high": price + idx * 0.1 + 1.0,
                "low": price + idx * 0.1 - 1.0,
                "close": price + idx * 0.1,
                "volume": 1000.0,
                "openinterest": 0.0,
            }
        )
    df = pd.DataFrame(rows).set_index("datetime")
    return bt.feeds.PandasData(dataname=df), df


def _dummy_feed_factory(meta: InstrumentMetadata) -> bt.feeds.PandasData:
    _ = meta
    feed, _df = _make_fixed_pandas_feed(num_bars=5)
    return feed


class _RecordingStrategy(bt.Strategy):
    def __init__(self) -> None:
        self.bar_count = 0
        self.fast_flag_at_start: bool | None = None

    def next(self) -> None:
        if self.fast_flag_at_start is None:
            self.fast_flag_at_start = bool(getattr(self, "_fast_simple_next", False))
        self.bar_count += 1


class TestAC5201EffectivePreflightAndFastPathDisable:
    """AC52-01: Effective-mode preflight after merging run(**kwargs), param restore, and fast-path disable."""

    def test_section_4_2_default_optdatas_optreturn_broker_coo_positive_example(
        self, tmp_path: Path
    ) -> None:
        """§4.2 verbatim positive example: default optdatas=True, optreturn=True, broker_coo=True passes."""
        cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        assert cerebro.p.optdatas is True
        assert cerebro.p.optreturn is True
        assert cerebro.p.broker_coo is True
        assert cerebro.p.cheat_on_open is False

        policy = HistoryPolicy(db_path=str(tmp_path / "history.sqlite"))
        cerebro.configure_history_policy(policy)
        feed, _ = _make_fixed_pandas_feed(num_bars=8)
        cerebro.adddata(feed, name="underlying")
        cerebro.add_dynamic_universe(
            catalog=(),
            feed_factory=_dummy_feed_factory,
            retirement_policy=RetirementPolicy(),
            fixed_window_budget=64,
        )
        cerebro.addstrategy(_RecordingStrategy)

        results = cerebro.run()
        assert len(results) == 1
        strat = results[0]
        assert strat.bar_count == 8
        assert strat.fast_flag_at_start is False
        assert isinstance(cerebro.last_run_id, str) and len(cerebro.last_run_id) == 32
        assert strat.run_id == cerebro.last_run_id

    def test_run_kwargs_override_bidirectional_and_restores_params_after_run(
        self, tmp_path: Path
    ) -> None:
        """run(**kwargs) overrides default preload=True/runonce=True and restores params in finally."""
        cerebro = (
            bt.Cerebro()
        )  # defaults: preload=True, runonce=True, exactbars=False, stdstats=True
        cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "hist.sqlite")))
        feed, _ = _make_fixed_pandas_feed(num_bars=6)
        cerebro.adddata(feed, name="master")
        cerebro.add_dynamic_universe(catalog=(), feed_factory=_dummy_feed_factory)
        cerebro.addstrategy(_RecordingStrategy)

        # Default params without override must fail preflight
        with pytest.raises(DynamicModeConfigurationError, match="runonce, preload, and oldsync"):
            cerebro.run()

        # Override via run(**kwargs) makes effective config valid
        results = cerebro.run(preload=False, runonce=False, exactbars=1, stdstats=False)
        assert len(results) == 1
        first_run_id = cerebro.last_run_id

        # Params must be restored back to constructor defaults after run()
        assert cerebro.p.preload is True
        assert cerebro.p.runonce is True
        assert cerebro.p.exactbars is False
        assert cerebro.p.stdstats is True

        # Reverse direction: valid constructor, illegal run(runonce=True) override must fail & restore
        cerebro_valid = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        cerebro_valid.configure_history_policy(
            HistoryPolicy(db_path=str(tmp_path / "hist2.sqlite"))
        )
        feed2, _ = _make_fixed_pandas_feed(num_bars=6)
        cerebro_valid.adddata(feed2, name="master")
        cerebro_valid.add_dynamic_universe(catalog=(), feed_factory=_dummy_feed_factory)
        with pytest.raises(DynamicModeConfigurationError):
            cerebro_valid.run(runonce=True)
        assert cerebro_valid.p.runonce is False

        # Second valid run assigns a fresh run_id
        results2 = cerebro_valid.run()
        assert len(results2) == 1
        assert cerebro_valid.last_run_id != first_run_id

    def test_missing_master_clock_rejected_before_empty_datas_early_return(
        self, tmp_path: Path
    ) -> None:
        """Empty self.datas must raise MissingMasterClockError instead of returning []."""
        cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "empty.sqlite")))
        with pytest.raises(MissingMasterClockError):
            cerebro.run()

    @pytest.mark.parametrize(
        "mutator,expected_exc",
        [
            ("no_history_policy", DynamicModeConfigurationError),
            ("exactbars_false", DynamicModeConfigurationError),
            ("optstrategy", DynamicModeConfigurationError),
            ("multi_strategy", DynamicModeConfigurationError),
            ("signal_strategy", DynamicModeConfigurationError),
            ("cheat_on_open", DynamicModeConfigurationError),
            ("broker_coo_direct", DynamicModeConfigurationError),
            ("broker_coc_direct", DynamicModeConfigurationError),
            ("cheat_timer", DynamicModeConfigurationError),
            ("quicknotify", DynamicModeConfigurationError),
            ("objcache", DynamicModeConfigurationError),
            ("order_history", DynamicModeConfigurationError),
            ("fund_history", DynamicModeConfigurationError),
            ("option_without_shortcash", DynamicModeConfigurationError),
            ("writer_true", DynamicModeConfigurationError),
            ("stdstats_true", UnsupportedAnalyzerError),
            ("buysell_observer", UnsupportedAnalyzerError),
            ("observer_multi", UnsupportedAnalyzerError),
            ("positions_value_analyzer", UnsupportedAnalyzerError),
            ("tradelogger_unbounded", UnsupportedAnalyzerError),
        ],
    )
    def test_preflight_capability_matrix_negative_cases(
        self, tmp_path: Path, mutator: str, expected_exc: type[Exception]
    ) -> None:
        cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        if mutator != "no_history_policy":
            cerebro.configure_history_policy(
                HistoryPolicy(db_path=str(tmp_path / f"{mutator}.sqlite"))
            )
        feed, _ = _make_fixed_pandas_feed(num_bars=6)
        cerebro.adddata(feed, name="master")
        cerebro.add_dynamic_universe(catalog=(), feed_factory=_dummy_feed_factory)

        if mutator == "exactbars_false":
            cerebro.p.exactbars = False
        elif mutator == "optstrategy":
            cerebro.optstrategy(bt.Strategy)
        elif mutator == "multi_strategy":
            cerebro.addstrategy(bt.Strategy)
            cerebro.addstrategy(bt.Strategy)
        elif mutator == "signal_strategy":
            cerebro.addstrategy(bt.SignalStrategy)
        elif mutator == "cheat_on_open":
            cerebro.p.cheat_on_open = True
        elif mutator == "broker_coo_direct":
            cerebro.broker.set_coo(True)
        elif mutator == "broker_coc_direct":
            cerebro.broker.set_coc(True)
        elif mutator == "cheat_timer":
            cerebro.add_timer(bt.timer.SESSION_START, cheat=True)
        elif mutator == "quicknotify":
            cerebro.p.quicknotify = True
        elif mutator == "objcache":
            cerebro.p.objcache = True
        elif mutator == "order_history":
            cerebro.add_order_history([[datetime.datetime(2024, 1, 2), 1, 100.0]])
        elif mutator == "fund_history":
            cerebro.set_fund_history([[datetime.datetime(2024, 1, 2), 100.0, 10000.0]])
        elif mutator == "option_without_shortcash":
            cerebro.broker = bt.brokers.BackBroker(shortcash=False)
            cerebro.broker.addcommissioninfo(BacktestOptionCommInfo(mult=10.0), name="OPT")
        elif mutator == "writer_true":
            cerebro.p.writer = True
        elif mutator == "stdstats_true":
            cerebro.p.stdstats = True
        elif mutator == "buysell_observer":
            cerebro.addobserver(bt.observers.BuySell)
        elif mutator == "observer_multi":
            cerebro.addobservermulti(bt.observers.Broker)
        elif mutator == "positions_value_analyzer":
            cerebro.addanalyzer(bt.analyzers.PositionsValue)
        elif mutator == "tradelogger_unbounded":

            class TradeLogger(bt.Observer):
                lines = ("dummy",)

            cerebro.addobserver(TradeLogger)

        with pytest.raises(expected_exc):
            cerebro.run()

    def test_plot_and_in_memory_writer_and_account_book_rejected(self, tmp_path: Path) -> None:
        cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=0, stdstats=False)
        cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "static.sqlite")))
        feed, _ = _make_fixed_pandas_feed(num_bars=5)
        cerebro.adddata(feed, name="master")
        cerebro.addwriter(bt.WriterFile, out=io.StringIO())
        with pytest.raises(DynamicModeConfigurationError, match="StringIO"):
            cerebro.run()

        with pytest.raises(DynamicModeConfigurationError, match="plot"):
            cerebro.plot()

        class _AccountBookAttemptStrategy(bt.Strategy):
            def start(self) -> None:
                bind_account_book(self, object())

        cerebro2 = bt.Cerebro(preload=False, runonce=False, exactbars=0, stdstats=False)
        cerebro2.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "ab.sqlite")))
        feed2, _ = _make_fixed_pandas_feed(num_bars=5)
        cerebro2.adddata(feed2, name="master")
        cerebro2.addstrategy(_AccountBookAttemptStrategy)
        with pytest.raises(DynamicModeConfigurationError, match="account_book"):
            cerebro2.run()


class TestAC5202StrictOrderingAndIdentityContracts:
    """AC52-02: Strict ID ordering never falls back to fixed Data0 while self.buy() keeps Data0 default."""

    def test_strict_instrument_methods_never_misorder_fixed_data0(self, tmp_path: Path) -> None:
        class _ProbeStrategy(bt.Strategy):
            def __init__(self) -> None:
                self.checked = False

            def next(self) -> None:
                if self.checked:
                    return
                self.checked = True
                assert self.active_datas == ()
                assert self.select_active_data(asset_class="option") == ()
                assert self.get_dynamic_data_status("OPT_FUTURE_999") == InstrumentStatus.UNKNOWN
                assert self.get_active_data("OPT_FUTURE_999") is None

                with pytest.raises(InactiveInstrumentError) as exc_info:
                    self.require_active_data("OPT_FUTURE_999")
                assert exc_info.value.instrument_id == "OPT_FUTURE_999"
                assert exc_info.value.status == InstrumentStatus.UNKNOWN.value

                for method_name in ("buy_instrument", "sell_instrument", "close_instrument"):
                    fn = getattr(self, method_name)
                    with pytest.raises(UnknownInstrumentError):
                        fn("OPT_FUTURE_999", size=1)
                    with pytest.raises(TypeError):
                        fn("OPT_FUTURE_999", size=1, data=self.data0)

                # Confirm zero orders were accidentally placed on fixed Data0
                assert len(self.broker.submitted) == 0
                assert len(self.broker.pending) == 0
                assert self.getposition(self.data0).size == 0

                # Legacy no-arg self.buy(size=1) still targets fixed Data0
                order = self.buy(size=1)
                assert order is not None
                assert order.data is self.data0

        cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "strict.sqlite")))
        feed, _ = _make_fixed_pandas_feed(num_bars=5)
        cerebro.adddata(feed, name="fixed_master")
        cerebro.add_dynamic_universe(catalog=(), feed_factory=_dummy_feed_factory)
        cerebro.addstrategy(_ProbeStrategy)
        strat = cerebro.run()[0]
        assert strat.checked is True
        assert strat.getposition(strat.data0).size == 1

    def test_instrument_metadata_and_settlement_validation(self) -> None:
        loc = SourceLocator(
            layout=SourceLayout.SHARD_BYTE_RANGE,
            path="/tmp/shard_001.csv",
            byte_start=128,
            byte_end=512,
        )
        meta = InstrumentMetadata(
            instrument_id="IO2406-C-4000",
            symbol="IO2406C4000",
            venue="CFFEX",
            asset_class=AssetClass.OPTION,
            known_at=datetime.datetime(2024, 1, 2),
            effective_at=datetime.datetime(2024, 1, 2),
            activation_at=datetime.datetime(2024, 1, 3),
            order_cutoff_at=datetime.datetime(2024, 6, 21, 14, 55),
            last_trade_at=datetime.datetime(2024, 6, 21, 15, 0),
            expiry_at=datetime.datetime(2024, 6, 21, 15, 0),
            underlying_id="IF000300",
            expiry_ym="202406",
            option_type=OptionType.CALL,
            strike=4000.0,
            multiplier=100.0,
            source=loc,
        )
        assert meta.asset_class == AssetClass.OPTION
        assert meta.option_type == OptionType.CALL
        assert isinstance(meta.known_at, float) and meta.known_at < meta.activation_at

        with pytest.raises(ValueError, match="known_at cannot exceed activation_at"):
            InstrumentMetadata(
                instrument_id="BAD_01",
                symbol="BAD",
                venue="SSE",
                asset_class="stock",
                known_at=datetime.datetime(2024, 2, 1),
                effective_at=datetime.datetime(2024, 1, 1),
                activation_at=datetime.datetime(2024, 1, 15),
            )

        with pytest.raises(ValueError, match="option instrument requires"):
            InstrumentMetadata(
                instrument_id="BAD_OPT",
                symbol="BAD_OPT",
                venue="SSE",
                asset_class="option",
                known_at=datetime.datetime(2024, 1, 1),
                effective_at=datetime.datetime(2024, 1, 1),
                activation_at=datetime.datetime(2024, 1, 2),
            )

        ev = SettlementEvent(
            instrument_id="IO2406-C-4000",
            at=datetime.datetime(2024, 6, 21, 15, 0),
            underlying_settlement_price=4050.0,
            settle_commission_per_contract=1.0,
        )
        assert ev.settlement_id.startswith("IO2406-C-4000@")


class TestR0BaselineDiagnosticsAndCalibration:
    """R0 frozen baseline reproduction (203 bars / 800 Order objects), option ledger, and SQLite schema."""

    @pytest.mark.parametrize("exactbars", [False, 1])
    def test_baseline_203_bars_200_orders_800_order_objects_reproduction(
        self, exactbars: bool | int
    ) -> None:
        """Reproduce Iteration 52 §2 baseline retention numbers prior to R3a archiving."""

        class _Alternating200OrderStrategy(bt.Strategy):
            def __init__(self) -> None:
                self.submitted_count = 0

            def next(self) -> None:
                if self.submitted_count < 200:
                    if self.submitted_count % 2 == 0:
                        self.buy(size=1)
                    else:
                        self.sell(size=1)
                    self.submitted_count += 1

        cerebro = bt.Cerebro(
            preload=False,
            runonce=False,
            exactbars=exactbars,
            stdstats=False,
        )
        cerebro.broker.setcash(100_000.0)
        cerebro.broker.setcommission(
            commission=0.01,
            commtype=bt.CommInfoBase.COMM_FIXED,
            stocklike=True,
            mult=1.0,
        )
        feed, df = _make_fixed_pandas_feed(num_bars=203, price=100.0)
        df_ref = weakref.ref(df)
        cerebro.adddata(feed, name="baseline_feed")
        cerebro.addstrategy(_Alternating200OrderStrategy)

        strat = cerebro.run()[0]
        broker = cerebro.broker

        # Exact baseline memory retention diagnostics from §2:
        assert len(broker.orders) == 200
        assert len({o.ref for o in broker.orders}) == 200
        assert len(strat._orders) == 600
        distinct_order_ids = {id(o) for o in broker.orders} | {id(o) for o in strat._orders}
        assert len(distinct_order_ids) == 800

        trades_for_feed = strat._trades[feed][0]
        assert len(trades_for_feed) == 100
        assert all(t.isclosed for t in trades_for_feed)
        assert len(strat.__dict__.get("_fee_correction_trades", {})) == 200
        assert len(strat.__dict__.get("_fee_corrections_applied", {})) == 0
        assert strat.getposition(feed).size == 0
        total_comm = sum(t.commission for t in trades_for_feed)
        assert total_comm == pytest.approx(200 * 0.01, abs=1e-9)
        assert df_ref() is not None and feed.p.dataname is df

    def test_option_4_stage_calibration_reference_and_comminfo(self) -> None:
        """Verify §6.2 frozen 4-stage option calibration (1000 -> 998 -> 977, net PnL -23)."""
        s0, s1, s2, s3 = compute_option_calibration_reference()
        assert (s0.cash, s0.reserved_margin, s0.available_cash, s0.equity) == (
            1000.0,
            0.0,
            1000.0,
            1000.0,
        )
        assert (
            s1.cash,
            s1.reserved_margin,
            s1.available_cash,
            s1.position_size,
            s1.mark_value,
            s1.equity,
        ) == (1028.0, 100.0, 928.0, -1.0, -30.0, 998.0)
        assert s2.equity == 998.0
        assert (
            s3.cash,
            s3.reserved_margin,
            s3.available_cash,
            s3.position_size,
            s3.mark_value,
            s3.equity,
            s3.closed_trade_net_pnl,
        ) == (977.0, 0.0, 977.0, 0.0, 0.0, 977.0, -23.0)

        ci = BacktestOptionCommInfo(
            commission=2.0,
            settle_commission=1.0,
            mult=10.0,
            seller_margin=100.0,
        )
        assert not hasattr(ci, "getpremiumvalue")
        assert ci.getvaluesize(-1.0, 3.0) == pytest.approx(-30.0)
        assert ci.getoperationcost(-1.0, 3.0) == pytest.approx(100.0)
        assert ci.getoperationcost(1.0, 3.0) == pytest.approx(30.0)
        assert ci.getcommission(-1.0, 3.0) == pytest.approx(2.0)
        assert ci._getcommission(-1.0, 5.0, False, role="settlement") == pytest.approx(1.0)

    def test_sqlite_wal_pragmas_ddl_and_query_plan_indexes(self, tmp_path: Path) -> None:
        db_path = tmp_path / "schema_probe.sqlite"
        policy = HistoryPolicy(db_path=str(db_path))

        writer_conn = sqlite3.connect(str(db_path))
        reader_conn = sqlite3.connect(str(db_path))
        try:
            w_pragmas = configure_sqlite_connection(writer_conn, role="writer", policy=policy)
            initialize_archive_schema(writer_conn)
            r_pragmas = configure_sqlite_connection(
                reader_conn, role="inproc_reader", policy=policy
            )

            # temp_store=1 means FILE; concurrent caches sum to <= 64 MiB (65536 KiB)
            assert w_pragmas["journal_mode"].lower() == "wal"
            assert w_pragmas["temp_store"] == 1
            assert r_pragmas["temp_store"] == 1
            assert abs(w_pragmas["cache_size"]) + abs(r_pragmas["cache_size"]) == 65536

            plan_rows = reader_conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT order_ref, status FROM order_events "
                "WHERE run_id = ? AND status = ? AND event_dt >= ? AND event_seq <= ? "
                "ORDER BY status, event_dt, event_seq LIMIT 100",
                ("run1", 4, 738886.0, 5000),
            ).fetchall()
            plan_text = " ".join(str(r) for r in plan_rows)
            assert "idx_order_events_status_dt_seq" in plan_text
            assert "USE TEMP B-TREE" not in plan_text
        finally:
            reader_conn.close()
            writer_conn.close()

    def test_order_info_typed_json_codec_cursor_binding_and_budgets(self) -> None:
        dt = datetime.datetime(2024, 5, 1, 14, 30, 0)
        d = datetime.date(2024, 5, 1)
        raw = {
            "tag": "alpha",
            "qty": decimal.Decimal("12.345"),
            "ts": dt,
            "day": d,
            "pair": (1, "x"),
        }
        encoded = encode_order_info_json(raw)
        decoded = decode_order_info_json(encoded)
        assert decoded == raw

        with pytest.raises(ValueError, match="non-finite"):
            encode_order_info_json({"bad": float("nan")})
        with pytest.raises(TypeError, match="non-serializable"):
            encode_order_info_json({"obj": object()})
        with pytest.raises(ValueError, match="exceeds limit"):
            encode_order_info_json({"big": "x" * 5000}, max_bytes=4096)

        fhash = compute_filter_sha256({"status": [4], "instrument_id": "IF2406"})
        token = encode_cursor_token(
            run_id="run_abc",
            snapshot_seq=128,
            last_sort_key=(738886.5, 120),
            filter_sha256=fhash,
        )
        snap, key = decode_cursor_token(
            token, expected_run_id="run_abc", expected_filter_sha256=fhash
        )
        assert snap == 128 and key == (738886.5, 120)
        with pytest.raises(HistoryCursorError):
            decode_cursor_token(token, expected_run_id="other_run", expected_filter_sha256=fhash)

        assert set(BENCHMARK_PROFILE_BUDGETS) == {"B0", "B1", "B2", "B3", "B4", "B5", "B6"}
        assert all(
            b.max_rss_bytes == 2 * 1024 * 1024 * 1024 for b in BENCHMARK_PROFILE_BUDGETS.values()
        )
