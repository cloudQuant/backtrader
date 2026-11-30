#!/usr/bin/env python
"""
Bokeh Application Core Classes

Provides integration between Backtrader and Bokeh
"""

import math
from collections import OrderedDict
from typing import Any

from backtrader.parameters import make_legacy_parameter_accessor
from backtrader.utils.log_message import get_logger

logger = get_logger(__name__)

try:
    import pandas as pd

    PANDAS_AVAILABLE = True
except ImportError:
    PANDAS_AVAILABLE = False

BOKEH_AVAILABLE = False
Panel: Any = None

try:
    from bokeh.layouts import gridplot
    from bokeh.models import ColumnDataSource, CrosshairTool, HoverTool
    from bokeh.plotting import figure

    BOKEH_AVAILABLE = True

    # Handle different Bokeh versions for Panel
    try:
        from bokeh.models import TabPanel as _Panel
    except ImportError:
        try:
            from bokeh.models.widgets import Panel as _Panel
        except ImportError:
            from bokeh.models import Panel as _Panel
    Panel = _Panel
except ImportError:
    # Bokeh is an optional dependency; BOKEH_AVAILABLE stays False when missing.
    logger.warning("app:44 suppressed ImportError")

from . import tabs as default_tabs  # noqa: E402
from .schemes import Tradimo  # noqa: E402

_logger = get_logger(__name__)


class FigurePage:
    """Figure Page

    Manages a group of related charts and data sources.
    """

    def __init__(self, strategy=None):
        """Initialize a FigurePage.

        Args:
            strategy: Strategy instance associated with this figure page.
        """
        self.strategy = strategy
        self.figures = []
        self.cds = None  # ColumnDataSource
        self._data = None

    def set_cds_columns_from_df(self, df):
        """Set CDS columns from DataFrame.

        Args:
            df: pandas DataFrame
        """
        if not BOKEH_AVAILABLE or df is None:
            return

        if self.cds is None:
            self.cds = ColumnDataSource(df.to_dict("list"))
        else:
            self.cds.data = df.to_dict("list")

    def get_cds_streamdata_from_df(self, df):
        """Get stream data from DataFrame.

        Args:
            df: pandas DataFrame

        Returns:
            dict: Stream data dictionary
        """
        if df is None or df.empty:
            return {}
        return df.to_dict("list")

    def get_cds_patchdata_from_series(self, series):
        """Get patch data from Series.

        Args:
            series: pandas Series

        Returns:
            tuple: (patch_data, stream_data)
        """
        if self.cds is None or "index" not in self.cds.data:
            return {}, {}
        try:
            pos = list(self.cds.data["index"]).index(series["index"])
        except ValueError:
            return {}, {}
        return {key: [(pos, series[key])] for key in self.cds.data if key in series}, {}


class Figure:
    """Single Figure

    Wraps a Bokeh figure.
    """

    def __init__(self, scheme=None):
        """Initialize a Figure.

        Args:
            scheme: Theme/scheme instance for styling the figure.
        """
        self.scheme = scheme
        self.figure = None
        self.cds = None
        self.buy_cds = None
        self.sell_cds = None

    def sync_signal_sources(self, df):
        """Project each execution once and only within this visible time window."""
        if self.buy_cds is None or self.sell_cds is None:
            return
        sources: dict[str, dict[str, list[object]]] = {
            "buy_fills": {"datetime": [], "price": []},
            "sell_fills": {"datetime": [], "price": []},
        }
        if df is not None and len(df):
            begin, end = df["datetime"].iloc[0], df["datetime"].iloc[-1]
            for column, target in sources.items():
                for executions in df[column]:
                    for dt, price in executions:
                        if begin <= dt <= end:
                            target["datetime"].append(dt)
                            target["price"].append(price)
        self.buy_cds.data = sources["buy_fills"]
        self.sell_cds.data = sources["sell_fills"]

    def get_cds_streamdata_from_df(self, df):
        """Get stream data from DataFrame."""
        if df is None or df.empty:
            return {}
        return df.to_dict("list")

    def get_cds_patchdata_from_series(self, series, fill_nan=None):
        """Patch an existing bar by its stable data index."""
        if self.cds is None or "index" not in self.cds.data:
            return {}, {}
        try:
            pos = list(self.cds.data["index"]).index(series["index"])
        except ValueError:
            return {}, {}
        return {key: [(pos, series[key])] for key in self.cds.data if key in series}, {}

    def fill_nan(self):
        """Return columns that need NaN filling."""
        return []


class BacktraderBokeh:
    """Backtrader Bokeh Application

    Provides the following features:
    - Create and manage figure pages
    - Generate Bokeh models
    - Data processing and formatting

    Args:
        style: Chart style, 'bar' or 'candle'
        scheme: Theme instance
        use_default_tabs: Whether to use default tabs
        filter: Data filter configuration
    candle_fallback_width_ms: Candle width for data with no usable interval (default 60000 ms)
    candle_max_inferred_gap_ms: Maximum gap considered for inferring a period (default 3600000 ms)

    Example:
        app = BacktraderBokeh(style='candle', scheme=Blackly())
        figid, figurepage = app.create_figurepage(strategy)
        panels = app.generate_model_panels()
    """

    params = (
        ("style", "bar"),
        ("scheme", None),
        ("use_default_tabs", True),
        ("filter", None),
        ("candle_fallback_width_ms", 60000.0),
        ("candle_max_inferred_gap_ms", 3600000.0),
    )

    def __init__(self, **kwargs):
        """Initialize BacktraderBokeh application.

        Args:
            **kwargs: Keyword arguments for configuration:
                - style: Chart style ('bar' or 'candle')
                - scheme: Theme instance for styling
                - use_default_tabs: Whether to use default tabs
                - filter: Data filter configuration
        """
        # Process parameters
        self.p = make_legacy_parameter_accessor(
            self.params,
            values={name: kwargs[name] for name, _default in self.params if name in kwargs},
            name=f"{self.__class__.__name__}Params",
        )

        for name in ("candle_fallback_width_ms", "candle_max_inferred_gap_ms"):
            value = getattr(self.p, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive finite number of milliseconds")

        # Set theme
        self.scheme = self.p.scheme
        if self.scheme is None:
            self.scheme = Tradimo()

        # Figure page storage
        self._figurepages = OrderedDict()
        self._figid_counter = 0

        # Current filter settings
        self._filter = self.p.filter or {}

        # Tab list
        self.tabs = []
        if self.p.use_default_tabs:
            self.tabs = [
                default_tabs.PerformanceTab,
                default_tabs.AnalyzerTab,
                default_tabs.MetadataTab,
                default_tabs.ConfigTab,
                default_tabs.LogTab,
                default_tabs.SourceTab,
            ]

    def create_figurepage(
        self,
        strategy,
        filldata=True,
        start=None,
        end=None,
        preserveidx=False,
        fill_gaps=False,
    ):
        """Create a figure page.

        Args:
            strategy: Strategy instance
            filldata: Whether to fill data
            start: Start index for data slicing
            end: End index for data slicing
            preserveidx: Keep original index values in source
            fill_gaps: Unused currently, for future compatibility

        Returns:
            tuple: (figid, figurepage)
        """
        figid = self._figid_counter
        self._figid_counter += 1

        figurepage = FigurePage(strategy)
        self._figurepages[figid] = figurepage

        if filldata:
            self._fill_figurepage(
                figurepage,
                strategy,
                start=start,
                end=end,
                preserveidx=preserveidx,
                fill_gaps=fill_gaps,
            )

        return figid, figurepage

    def _fill_figurepage(
        self,
        figurepage,
        strategy,
        start=None,
        end=None,
        preserveidx=False,
        fill_gaps=False,
    ):
        """Fill figure page with data.

        Args:
            figurepage: Figure page instance
            strategy: Strategy instance
            start: Start index for data slicing
            end: End index for data slicing
            preserveidx: Keep original index values in source
            fill_gaps: Unused currently, for future compatibility
        """
        if not BOKEH_AVAILABLE or not PANDAS_AVAILABLE:
            return

        if strategy is None or not hasattr(strategy, "datas") or not strategy.datas:
            return

        data = self._select_data(strategy, getattr(figurepage, "_filter", self._filter))
        if data is None:
            return

        # Create DataFrame
        df_data = self._create_dataframe(data, strategy, preserveidx=True)

        if df_data is not None:
            # Add trade signal data
            df_data = self._add_trade_signals(df_data, strategy, data=data)
            df_data = self._slice_dataframe(df_data, start=start, end=end, preserveidx=preserveidx)

            figurepage._data = df_data
            figurepage.cds = ColumnDataSource(df_data.to_dict("list"))

            # Create main figure (price + trade signals)
            main_figure = self._create_main_figure(df_data, strategy)
            if main_figure is not None:
                figurepage.figures.append(main_figure)

            # Create equity curve figure
            equity_figure = self._create_equity_figure(df_data, strategy)
            if equity_figure is not None:
                figurepage.figures.append(equity_figure)

            # Create drawdown figure
            drawdown_figure = self._create_drawdown_figure(df_data, strategy)
            if drawdown_figure is not None:
                figurepage.figures.append(drawdown_figure)

    def _create_dataframe(self, data, strategy, start=None, end=None, preserveidx=False):
        """Create DataFrame from data source.

        Args:
            data: Data source
            strategy: Strategy instance
            start: Start index for slicing
            end: End index for slicing
            preserveidx: Keep original index values in source

        Returns:
            pandas.DataFrame
        """
        if not PANDAS_AVAILABLE:
            return None

        length = len(data)
        if length == 0:
            return None

        df_dict = {
            "index": list(range(length)),
        }

        # Add datetime
        try:
            df_dict["datetime"] = [data.datetime.datetime(-length + i + 1) for i in range(length)]
        except Exception:
            logger.warning("app:329 fallback on Exception")
            df_dict["datetime"] = list(range(length))

        # Add OHLCV data
        for name in ["open", "high", "low", "close", "volume"]:
            if hasattr(data, name):
                line = getattr(data, name)
                try:
                    df_dict[name] = [line[-length + i + 1] for i in range(length)]
                except Exception:
                    logger.warning("app:338 fallback on Exception")
                    df_dict[name] = [0] * length

        df = pd.DataFrame(df_dict)
        df.attrs["bt_timezone"] = getattr(data.datetime, "_tz", None)
        df.attrs["bt_timeframe"] = getattr(data, "_timeframe", None)
        df.attrs["bt_compression"] = getattr(data, "_compression", None)
        return self._slice_dataframe(df, start=start, end=end, preserveidx=preserveidx)

    def _slice_dataframe(self, df, start=None, end=None, preserveidx=False):
        """Slice dataframe by index.

        Args:
            df: Source dataframe
            start: Start index (inclusive)
            end: End index (exclusive)
            preserveidx: Keep original index instead of sequential index column

        Returns:
            pandas.DataFrame
        """
        if df.empty:
            return df

        length = len(df)
        if start is None:
            start = 0
        if end is None:
            end = length

        try:
            start = int(start)
        except (TypeError, ValueError):
            start = 0
        try:
            end = int(end)
        except (TypeError, ValueError):
            end = length

        if start < 0:
            start = length + start
        if end < 0:
            end = length + 1 + end

        if start < 0:
            start = 0
        if end < 0:
            end = 0
        if start > length:
            start = length
        if end > length:
            end = length

        df = df.iloc[start:end].copy()

        if not preserveidx:
            df = df.reset_index(drop=True)
            df["index"] = list(range(len(df)))

        return df

    def _add_trade_signals(self, df, strategy, data=None):
        """Add trade signal data to DataFrame.

        Args:
            df: DataFrame
            strategy: Strategy instance

        Returns:
            DataFrame: DataFrame with trade signals added
        """
        # Initialize trade signal columns
        df = df.copy()
        df["buy_signal"] = None
        df["sell_signal"] = None
        df["buy_price"] = None
        df["sell_price"] = None
        df["buy_fills"] = [[] for _ in range(len(df))]
        df["sell_fills"] = [[] for _ in range(len(df))]
        if "close" in df and "open" in df:
            is_up = [close >= op for op, close in zip(df["open"], df["close"], strict=True)]
            df["candle_color"] = [self.scheme.barup if up else self.scheme.bardown for up in is_up]
            df["candle_wick_color"] = [
                self.scheme.barup_wick if up else self.scheme.bardown_wick for up in is_up
            ]
            df["candle_outline_color"] = [
                self.scheme.barup_outline if up else self.scheme.bardown_outline for up in is_up
            ]
            df["candle_width"] = self._candle_widths(df)

        # Notification clones may carry the same history.  A bit is identified
        # by order ref and its index in that order's append-only execution deque.
        # Only p2 bits existed when each notification was cloned.
        from bisect import bisect_right

        from ..utils.date import num2date

        orders = list(getattr(strategy, "_orders", ()))
        orders += list(getattr(strategy, "_orderspending", ()))
        seen = set()
        timestamps = list(df["datetime"])
        feed_tz = getattr(getattr(data, "datetime", None), "_tz", None)
        for order in orders:
            if getattr(order, "owner", None) is not strategy or (
                data is not None and order.data is not data
            ):
                continue
            executed = getattr(order, "executed", None)
            bits = getattr(executed, "exbits", ())
            count = getattr(executed, "p2", len(bits))
            ref = getattr(order, "ref", None)
            if ref is None:
                continue
            for bit_idx, bit in enumerate(list(bits)[:count]):
                key = (ref, bit_idx)
                if key in seen or not bit.size:
                    continue
                seen.add(key)
                try:
                    dt = num2date(bit.dt, tz=feed_tz)
                    index = bisect_right(timestamps, dt) - 1
                except (TypeError, ValueError, OverflowError):
                    logger.debug("skip execution with invalid time", exc_info=True)
                    continue
                if index < 0:
                    continue
                row_label = df.index[index]
                side = "buy" if bit.size > 0 else "sell"
                df.at[row_label, side + "_fills"].append((dt, bit.price))
                df.at[row_label, side + "_signal"] = True
                df.at[row_label, side + "_price"] = bit.price

        # Add equity curve data
        df = self._add_equity_data(df, strategy)

        return df

    def _candle_widths(self, df):
        """Return causal Bokeh datetime widths in milliseconds.

        Declared fixed periods take priority. When the period is unknown, use
        only repeated positive gaps no greater than the configured cap. A
        single sparse gap cannot establish a sampling interval. Bars before
        confirmation use the explicit width fallback; a weekend/session break
        cannot widen subsequent candles.
        """
        import datetime

        from ..dataseries import TimeFrame

        period_ms = {
            TimeFrame.MicroSeconds: 0.001,
            TimeFrame.Seconds: 1000.0,
            TimeFrame.Minutes: 60000.0,
            TimeFrame.Days: 86400000.0,
            TimeFrame.Weeks: 7 * 86400000.0,
            TimeFrame.Months: 28 * 86400000.0,
            TimeFrame.Years: 365 * 86400000.0,
        }.get(df.attrs.get("bt_timeframe"))
        compression = df.attrs.get("bt_compression")
        if (
            period_ms is not None
            and not isinstance(compression, bool)
            and isinstance(compression, (int, float))
            and math.isfinite(compression)
            and compression > 0
        ):
            return [0.7 * period_ms * compression] * len(df)

        fallback = float(self.p.candle_fallback_width_ms)
        cap = float(self.p.candle_max_inferred_gap_ms)
        widths = []
        candidate = None
        repetitions = 0
        confirmed = None
        previous = None
        for current in df["datetime"]:
            if isinstance(current, (datetime.datetime, pd.Timestamp)) and not pd.isna(current):
                if previous is not None:
                    try:
                        gap = (current - previous).total_seconds() * 1000
                    except (TypeError, ValueError, OverflowError):
                        gap = 0
                    if 0 < gap <= cap:
                        # A shorter observed gap is already sufficient to cap
                        # a previously confirmed width without future overlap.
                        if confirmed is not None and gap < confirmed:
                            confirmed = gap
                        if candidate is None or gap < candidate * 0.99:
                            candidate, repetitions = gap, 1
                        elif abs(gap - candidate) <= candidate * 0.01:
                            repetitions += 1
                        if repetitions >= 2:
                            confirmed = (
                                candidate if confirmed is None else min(confirmed, candidate)
                            )
                previous = current
            widths.append(0.7 * confirmed if confirmed is not None else fallback)
        return widths

    def _equity_from_broker_observer(self, strategy, df):
        """Align observer values by the strategy clock, including sparse feeds."""
        values = [None] * len(df)
        for obs in getattr(strategy, "observers", []):
            if obs.__class__.__name__ != "Broker" or not hasattr(obs.lines, "value"):
                continue
            line = obs.lines.value
            length = len(line)
            try:
                clock = list(strategy.lines.datetime.plot())
                if len(clock) < length:
                    return values
                from ..utils.date import num2date

                by_time = {
                    num2date(dt): value
                    for dt, value in zip(clock[-length:], line.plotrange(0, length), strict=True)
                }
                return [
                    by_time.get(dt.to_pydatetime() if hasattr(dt, "to_pydatetime") else dt)
                    for dt in df["datetime"]
                ]
            except (AttributeError, IndexError, TypeError, ValueError):
                logger.warning("Cannot align Broker observer to strategy clock", exc_info=True)
                return values
        return values

    def _equity_from_timereturn(self, df, strategy, equity_values):
        """Fill equity_values in-place from a TimeReturn analyzer (fallback)."""
        time_return = None
        return_timeframe = None
        for analyzer in getattr(strategy, "analyzers", []):
            if analyzer.__class__.__name__ == "TimeReturn":
                try:
                    time_return = analyzer.get_analysis()
                    return_timeframe = getattr(analyzer, "timeframe", None)
                except Exception as e:
                    logger.debug("Failed to get TimeReturn analysis: %s", e)
                break

        if not time_return:
            return

        # Daily and coarser TimeReturn keys are period labels, not proof of
        # their completion time on an intraday feed. Suppress the projection
        # until that availability is explicitly supplied.
        from ..dataseries import TimeFrame

        feed_timeframe = df.attrs.get("bt_timeframe")
        if (
            return_timeframe is not None
            and return_timeframe >= TimeFrame.Days
            and feed_timeframe is not None
            and feed_timeframe < TimeFrame.Days
        ):
            return

        try:
            start_cash = getattr(getattr(strategy, "broker", None), "startingcash", None)
        except Exception:
            logger.warning("Cannot read starting cash for Bokeh equity", exc_info=True)
            return
        if not isinstance(start_cash, (int, float)) or not math.isfinite(start_cash):
            return
        if any(
            not isinstance(ret, (int, float)) or not math.isfinite(ret)
            for ret in time_return.values()
        ):
            return

        # Date-only keys do not establish intraday availability. Never treat a
        # daily label as if the end-of-day return were known at midnight.
        import datetime

        try:
            feed_timezone = df.attrs.get("bt_timezone")
            strategy_timezone = getattr(getattr(strategy, "datetime", None), "_tz", None)

            def normalized(value, timezone):
                if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
                    raise ValueError("date-only return key has no availability time")
                stamp = pd.Timestamp(value)
                if pd.isna(stamp):
                    raise ValueError("invalid timestamp")
                if stamp.tzinfo is None and timezone is not None:
                    stamp = stamp.tz_localize(timezone)
                return stamp

            rows = [normalized(dt, feed_timezone) for dt in df["datetime"]]
            returns = sorted(
                (normalized(dt, strategy_timezone), ret) for dt, ret in time_return.items()
            )
            awareness = {stamp.tzinfo is not None for stamp in rows}
            awareness.update(stamp.tzinfo is not None for stamp, _ in returns)
            if len(awareness) > 1:
                raise ValueError("cannot compare aware and naive timestamps without timezone")
        except Exception:
            logger.warning("Cannot align TimeReturn timestamps with the data clock", exc_info=True)
            return

        cumulative = start_cash
        ret_idx = 0
        for i, row_time in enumerate(rows):
            while ret_idx < len(returns) and returns[ret_idx][0] <= row_time:
                cumulative *= 1 + returns[ret_idx][1]
                ret_idx += 1
            equity_values[i] = cumulative

    @staticmethod
    def _compute_drawdown(df, equity_values):
        """Fill df['drawdown']/['drawdown_pct'] from the equity curve."""
        df["drawdown"] = None
        df["drawdown_pct"] = None

        max_equity = None
        for i, eq in enumerate(equity_values):
            if eq is not None:
                if max_equity is None or eq > max_equity:
                    max_equity = eq
                if max_equity > 0:
                    dd = max_equity - eq
                    dd_pct = (dd / max_equity) * 100
                    df.loc[df.index[i], "drawdown"] = dd
                    df.loc[df.index[i], "drawdown_pct"] = dd_pct

    def _add_equity_data(self, df, strategy):
        """Add equity curve data.

        Args:
            df: DataFrame
            strategy: Strategy instance

        Returns:
            DataFrame
        """
        # Get equity data from Broker observer
        equity_values = self._equity_from_broker_observer(strategy, df)

        # If no Broker observer, try to calculate from TimeReturn analyzer
        if all(v is None for v in equity_values):
            self._equity_from_timereturn(df, strategy, equity_values)

        df["equity"] = equity_values

        # Calculate drawdown
        self._compute_drawdown(df, equity_values)
        df["drawdown_plot"] = -pd.to_numeric(df["drawdown_pct"], errors="coerce")
        return df

    def _create_main_figure(self, df, strategy=None):
        """Create main figure (price + trade signals).

        Args:
            df: DataFrame
            strategy: Strategy instance

        Returns:
            Figure instance
        """
        if not BOKEH_AVAILABLE:
            return None

        fig = Figure(self.scheme)

        # Create Bokeh figure
        fig.figure = figure(
            title="Price & Trade Signals",
            x_axis_type="datetime" if "datetime" in df.columns else "linear",
            height=self.scheme.plot_height,
            sizing_mode=self.scheme.plot_sizing_mode,
            tools="pan,wheel_zoom,box_zoom,reset,save",
            toolbar_location=self.scheme.toolbar_location,
        )

        # Apply theme style
        self._apply_scheme_to_figure(fig.figure)

        fig.cds = ColumnDataSource(df.to_dict("list"))

        # Plot price data
        if self.p.style == "candle" and all(
            col in df.columns for col in ["open", "high", "low", "close"]
        ):
            self._plot_candlestick(fig, df)
        else:
            self._plot_line(fig, df)

        # Plot trade signals
        self._plot_trade_signals(fig, df)

        # Add crosshair
        crosshair = CrosshairTool(line_color=self.scheme.crosshair_line_color)
        fig.figure.add_tools(crosshair)

        # Add HoverTool
        hover = HoverTool(
            tooltips=[
                ("Date", "@datetime{%F}"),
                ("Open", "@open{0.2f}"),
                ("High", "@high{0.2f}"),
                ("Low", "@low{0.2f}"),
                ("Close", "@close{0.2f}"),
            ],
            formatters={"@datetime": "datetime"},
            mode="vline",
        )
        fig.figure.add_tools(hover)

        return fig

    def _plot_trade_signals(self, fig, df):
        """Plot trade signal markers.

        Args:
            fig: Figure instance
            df: DataFrame
        """
        fig.buy_cds = ColumnDataSource({"datetime": [], "price": []})
        fig.sell_cds = ColumnDataSource({"datetime": [], "price": []})
        fig.sync_signal_sources(df)
        fig.figure.triangle(
            x="datetime",
            y="price",
            source=fig.buy_cds,
            size=12,
            color="#00ff00",
            alpha=0.8,
            legend_label="Buy",
        )
        fig.figure.inverted_triangle(
            x="datetime",
            y="price",
            source=fig.sell_cds,
            size=12,
            color="#ff0000",
            alpha=0.8,
            legend_label="Sell",
        )
        fig.figure.legend.location = "top_left"
        fig.figure.legend.click_policy = "hide"

    def _create_equity_figure(self, df, strategy):
        """Create equity curve figure.

        Args:
            df: DataFrame
            strategy: Strategy instance

        Returns:
            Figure instance
        """
        if not BOKEH_AVAILABLE:
            return None

        if "equity" not in df.columns or df["equity"].isna().all():
            return None

        fig = Figure(self.scheme)

        # Create Bokeh figure
        fig.figure = figure(
            title="Equity Curve",
            x_axis_type="datetime" if "datetime" in df.columns else "linear",
            height=int(self.scheme.plot_height * 0.6),
            sizing_mode=self.scheme.plot_sizing_mode,
            tools="pan,wheel_zoom,box_zoom,reset,save",
            toolbar_location=self.scheme.toolbar_location,
        )

        # Apply theme style
        self._apply_scheme_to_figure(fig.figure)

        x_col = "datetime" if "datetime" in df.columns else "index"

        fig.cds = ColumnDataSource(df.to_dict("list"))
        fig.figure.line(
            x=x_col,
            y="equity",
            source=fig.cds,
            line_width=2,
            color="#2196F3",
            legend_label="Equity",
        )

        # Add crosshair
        crosshair = CrosshairTool(line_color=self.scheme.crosshair_line_color)
        fig.figure.add_tools(crosshair)

        fig.figure.legend.location = "top_left"

        return fig

    def _create_drawdown_figure(self, df, strategy):
        """Create drawdown figure.

        Args:
            df: DataFrame
            strategy: Strategy instance

        Returns:
            Figure instance
        """
        if not BOKEH_AVAILABLE:
            return None

        if "drawdown_pct" not in df.columns or df["drawdown_pct"].isna().all():
            return None

        fig = Figure(self.scheme)

        # Create Bokeh figure
        fig.figure = figure(
            title="Drawdown (%)",
            x_axis_type="datetime" if "datetime" in df.columns else "linear",
            height=int(self.scheme.plot_height * 0.5),
            sizing_mode=self.scheme.plot_sizing_mode,
            tools="pan,wheel_zoom,box_zoom,reset,save",
            toolbar_location=self.scheme.toolbar_location,
        )

        # Apply theme style
        self._apply_scheme_to_figure(fig.figure)

        x_col = "datetime" if "datetime" in df.columns else "index"

        fig.cds = ColumnDataSource(df.to_dict("list"))
        fig.figure.varea(
            x=x_col,
            y1=0,
            y2="drawdown_plot",
            source=fig.cds,
            fill_color="#f44336",
            fill_alpha=0.5,
            legend_label="Drawdown",
        )
        fig.figure.line(x=x_col, y="drawdown_plot", source=fig.cds, line_width=1, color="#d32f2f")

        # Add crosshair
        crosshair = CrosshairTool(line_color=self.scheme.crosshair_line_color)
        fig.figure.add_tools(crosshair)

        fig.figure.legend.location = "bottom_left"
        fig.figure.y_range.flipped = False

        return fig

    def _apply_scheme_to_figure(self, fig):
        """Apply theme style to figure.

        Args:
            fig: Bokeh figure
        """
        fig.background_fill_color = self.scheme.background_fill
        fig.border_fill_color = self.scheme.border_fill

        fig.xgrid.grid_line_color = self.scheme.grid_line_color
        fig.ygrid.grid_line_color = self.scheme.grid_line_color

        fig.xaxis.axis_line_color = self.scheme.axis_line_color
        fig.yaxis.axis_line_color = self.scheme.axis_line_color

        fig.xaxis.major_tick_line_color = self.scheme.tick_line_color
        fig.yaxis.major_tick_line_color = self.scheme.tick_line_color

        fig.xaxis.axis_label_text_color = self.scheme.axis_label_text_color
        fig.yaxis.axis_label_text_color = self.scheme.axis_label_text_color

        fig.title.text_color = self.scheme.plot_title_text_color

    def _plot_candlestick(self, fig, df):
        """Plot candlestick chart.

        Args:
            fig: Figure instance
            df: DataFrame
        """
        if "datetime" not in df.columns:
            return

        # Both directions use per-row fields on the same live-updated source.
        fig.figure.segment(
            x0="datetime",
            y0="high",
            x1="datetime",
            y1="low",
            source=fig.cds,
            color="candle_wick_color",
        )
        fig.figure.vbar(
            x="datetime",
            width="candle_width",
            top="open",
            bottom="close",
            source=fig.cds,
            fill_color="candle_color",
            line_color="candle_outline_color",
        )

    def _plot_line(self, fig, df):
        """Plot line chart.

        Args:
            fig: Figure instance
            df: DataFrame
        """
        x_col = "datetime" if "datetime" in df.columns else "index"

        if "close" in df.columns:
            fig.figure.line(
                x=x_col,
                y="close",
                source=fig.cds,
                line_width=self.scheme.line_width,
                color=self.scheme.barup,
            )

    def get_figurepage(self, figid):
        """Get figure page.

        Args:
            figid: Figure page ID

        Returns:
            FigurePage instance or None
        """
        return self._figurepages.get(figid)

    @staticmethod
    def _select_data(strategy, filter_config):
        if strategy is None or not strategy.datas:
            return None
        name = (filter_config or {}).get("dataname")
        if name is None:
            return strategy.datas[0]
        return next(
            (
                data
                for i, data in enumerate(strategy.datas)
                if (getattr(data, "_name", "") or f"Data{i}") == name
            ),
            None,
        )

    def _refresh_live_data(self, figurepage):
        strategy = figurepage.strategy
        data = self._select_data(strategy, getattr(figurepage, "_filter", None))
        if data is None:
            return
        df = self._create_dataframe(data, strategy, preserveidx=True)
        if df is not None:
            figurepage._data = self._add_trade_signals(df, strategy, data=data)

    def get_last_idx(self, figid):
        """Get last data index of figure page.

        Args:
            figid: Figure page ID

        Returns:
            int: Last index
        """
        figurepage = self.get_figurepage(figid)
        if figurepage is not None and getattr(figurepage, "_live", False):
            self._refresh_live_data(figurepage)
        if figurepage is None or figurepage._data is None:
            return -1

        if "index" in figurepage._data.columns:
            return figurepage._data["index"].iloc[-1]
        return len(figurepage._data) - 1

    def generate_data(
        self, figid=None, start=None, end=None, back=None, preserveidx=False, fill_gaps=False
    ):
        """Generate chart data.

        Args:
            figid: Figure page ID
            start: Start index
            end: End index
            back: Number of bars to look back
            preserveidx: Whether to preserve original index
            fill_gaps: Whether to fill gaps

        Returns:
            pandas.DataFrame
        """
        if not PANDAS_AVAILABLE:
            return None

        figurepage = self.get_figurepage(figid) if figid is not None else None

        if figurepage is not None and getattr(figurepage, "_live", False):
            self._refresh_live_data(figurepage)
        if figurepage is None or figurepage._data is None:
            return pd.DataFrame()

        df = figurepage._data.copy()

        # Apply range limits
        if back is not None:
            if end is not None:
                start_idx = max(0, end - back + 1)
                df = df.iloc[start_idx : end + 1]
            else:
                df = df.tail(back)
        elif start is not None:
            if "index" in df.columns:
                df = df[df["index"] > start]
            else:
                df = df.iloc[start:]

        if not preserveidx:
            df = df.reset_index(drop=True)

        return df

    def update_figurepage(self, filter=None):
        """Update figure page.

        Args:
            filter: Filter configuration
        """
        if filter is not None:
            self._filter = filter

    def generate_model_panels(self, figurepages=None):
        """Generate model panels.

        Returns:
            list: Panel list
        """
        if not BOKEH_AVAILABLE:
            return []

        panels = []
        source_pages = figurepages
        if source_pages is None:
            source_pages = self._figurepages.items()

        for figid, figurepage in source_pages:
            # Create chart panel
            if figurepage.figures:
                figures = [fig.figure for fig in figurepage.figures if fig.figure is not None]
                if figures:
                    grid = gridplot(
                        [[fig] for fig in figures], sizing_mode=self.scheme.plot_sizing_mode
                    )
                    panel = Panel(child=grid, title="Charts")
                    panels.append(panel)

        return panels

    def build_model(self, figurepages=None):
        """Build a bokeh model from figure pages.

        Args:
            figurepages: Iterable of (figid, figurepage) tuples. Defaults to all.

        Returns:
            Tabs model or None
        """
        if not BOKEH_AVAILABLE:
            return None

        from bokeh.models import Tabs

        panels = self.generate_model_panels(figurepages=figurepages)
        if not panels:
            return None

        return Tabs(tabs=[panel for panel in panels if panel is not None])

    def build_full_model(self, figurepage=None, figurepages=None):
        """Build a Tabs model with chart panels plus the extra tabs.

        Extra tabs (Performance/Analyzer/Metadata/Config/Log/Source) are attached
        to a single figure page. This is the reusable build path used by both
        ``plot()`` and the cerebro-compatible ``BokehPlot`` adapter; it performs
        no display and writes no file.

        Args:
            figurepage: FigurePage to attach the extra tabs to. If ``None``, the
                most recently created figure page is used, or the extra tabs are
                skipped when no figure page exists.
            figurepages: Iterable of ``(figid, figurepage)`` tuples for the chart
                panels. Defaults to all accumulated figure pages.

        Returns:
            Bokeh ``Tabs`` model, or ``None`` if bokeh is unavailable or no
            panels could be generated.
        """
        if not BOKEH_AVAILABLE:
            _logger.error("Bokeh is not available")
            return None

        model = self.build_model(figurepages=figurepages)
        panels = list(model.tabs) if model is not None else []

        # Extra tabs attach to a single figure page; prefer the explicit one,
        # else fall back to the most recently created.
        if figurepage is None and self._figurepages:
            figurepage = next(reversed(self._figurepages.values()))

        if figurepage is not None:
            for tab_class in self.tabs:
                tab = tab_class(self, figurepage, None)
                if tab.is_useable():
                    panels.append(tab.get_panel())

        if not panels:
            _logger.warning("No panels generated")
            return None

        from bokeh.models import Tabs

        if model is not None:
            model.tabs = [p for p in panels if p is not None]
            return model
        return Tabs(tabs=[p for p in panels if p is not None])

    def plot(self, strategy=None, show=True, filename=None):
        """Bindto strategy and generate static chart.

        Args:
            strategy: Strategy instance
            show: Whether to show chart
            filename: Save filename

        Returns:
            Bokeh model or None
        """
        if not BOKEH_AVAILABLE:
            _logger.error("Bokeh is not available")
            return None

        if strategy is None:
            _logger.warning("No strategy provided")
            return None

        # Create figure page
        figid, figurepage = self.create_figurepage(strategy, filldata=True)

        model = self.build_full_model(figurepage=figurepage)
        if model is None:
            return None

        if show:
            from bokeh.io import show as bokeh_show

            bokeh_show(model)

        if filename:
            from bokeh.io import output_file, save

            output_file(filename)
            save(model)

        return model
