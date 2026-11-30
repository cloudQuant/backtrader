#!/usr/bin/env python
"""
Performance metrics calculator.

Extracts and calculates all performance metrics from strategies and analyzers.
"""

import math
from collections.abc import Mapping

from ..utils.log_message import get_logger

logger = get_logger(__name__)


class PerformanceCalculator:
    """Unified performance metrics calculator.

    Extracts and calculates all performance metrics from strategies and analyzers, including:
    - PnL metrics: total return, annual return, cumulative return
    - Risk metrics: max drawdown, Sharpe ratio, SQN, Calmar ratio
    - Trade statistics: win rate, profit/loss ratio, average profit/loss

    Attributes:
        strategy: Strategy instance

    Usage example:
        calc = PerformanceCalculator(strategy)
        metrics = calc.get_all_metrics()
        print(f"Sharpe ratio: {metrics['sharpe_ratio']}")
        print(f"SQN rating: {metrics['sqn_human']}")
    """

    def __init__(self, strategy):
        """Initialize the performance calculator.

        Args:
            strategy: backtrader strategy instance (result from run())
        """
        self.strategy = strategy
        self._analyzers = getattr(strategy, "analyzers", None)
        self._broker = getattr(strategy, "broker", None)

    def get_all_metrics(self):
        """Return dictionary of all performance metrics.

        Returns:
            dict: Dictionary containing all performance metrics
        """
        metrics = {}
        pnl_metrics = self.get_pnl_metrics()
        metrics.update(pnl_metrics)
        metrics.update(self.get_risk_metrics(pnl_metrics=pnl_metrics))
        metrics.update(self.get_trade_metrics())
        metrics.update(self.get_kpi_metrics())
        return metrics

    def get_pnl_metrics(self):
        """Get profit and loss related metrics.

        Returns:
            dict: PnL metrics dictionary
        """
        metrics = {
            "start_cash": self._get_start_cash(),
            "end_value": self._get_end_value(),
            "rpl": None,  # Realized profit/loss
            "total_return": None,  # Total return %
            "annual_return": None,  # Annual return %
            "result_won_trades": None,
            "result_lost_trades": None,
            "profit_factor": None,
            "rpl_per_trade": None,
        }

        # Calculate basic returns
        start_cash = metrics["start_cash"]
        end_value = metrics["end_value"]

        if start_cash is not None and end_value is not None:
            if math.isfinite(start_cash) and math.isfinite(end_value):
                metrics["rpl"] = end_value - start_cash
                if start_cash != 0:
                    metrics["total_return"] = 100 * (end_value / start_cash - 1)
            else:
                logger.debug(
                    "Skipping basic PnL metric calculation for invalid broker values: start_cash=%s, end_value=%s",
                    start_cash,
                    end_value,
                )

        # Get trade statistics from TradeAnalyzer
        trade_analysis = self._get_analyzer_result("tradeanalyzer")
        if trade_analysis:
            self._apply_trade_metrics(metrics, trade_analysis)

        # Calculate annual return
        bt_period_days = self._get_backtest_days()
        if bt_period_days and bt_period_days > 0 and metrics["total_return"] is not None:
            total_return_decimal = metrics["total_return"] / 100
            compound_ratio = 1 + total_return_decimal
            if math.isfinite(compound_ratio) and compound_ratio > 0:
                metrics["annual_return"] = 100 * (compound_ratio ** (365.25 / bt_period_days) - 1)
            else:
                logger.debug(
                    "Skipping annual_return calculation for invalid compound ratio: %s",
                    compound_ratio,
                )

        return metrics

    def _apply_trade_metrics(self, metrics, trade_analysis):
        """Fill rpl / won-lost / profit_factor / rpl_per_trade into ``metrics``
        from a TradeAnalyzer result dict. Extracted from get_pnl_metrics."""
        pnl = trade_analysis.get("pnl", {})
        if trade_analysis.get("pnl_status") == "PNL_INCOMPLETE" or pnl is None:
            # Broker account-value changes are not a substitute for unknown
            # realized trade economics.
            metrics["rpl"] = None
            return
        net = pnl.get("net", {}) if isinstance(pnl, Mapping) else {}
        if net is None:
            metrics["rpl"] = None
            return
        if not isinstance(net, Mapping):
            net = {}

        if "total" in net:
            metrics["rpl"] = net["total"]

        won = trade_analysis.get("won", {})
        lost = trade_analysis.get("lost", {})
        won_pnl = won.get("pnl", {}) if isinstance(won, Mapping) else {}
        lost_pnl = lost.get("pnl", {}) if isinstance(lost, Mapping) else {}

        metrics["result_won_trades"] = (
            won_pnl.get("total") if isinstance(won_pnl, Mapping) else None
        )
        metrics["result_lost_trades"] = (
            lost_pnl.get("total") if isinstance(lost_pnl, Mapping) else None
        )

        # Calculate profit factor
        result_won_trades = metrics["result_won_trades"]
        result_lost_trades = metrics["result_lost_trades"]
        if all(
            isinstance(value, (int, float)) and math.isfinite(value)
            for value in (result_won_trades, result_lost_trades)
        ):
            if result_lost_trades != 0:
                metrics["profit_factor"] = abs(result_won_trades / result_lost_trades)
        elif result_won_trades is not None or result_lost_trades is not None:
            logger.debug(
                "Skipping profit_factor calculation for invalid trade PnL totals: won=%s, lost=%s",
                result_won_trades,
                result_lost_trades,
            )

        # Average profit/loss per trade
        total = trade_analysis.get("total", {})
        closed = total.get("closed", 0)
        if (
            isinstance(closed, (int, float))
            and math.isfinite(closed)
            and closed > 0
            and isinstance(metrics["rpl"], (int, float))
            and math.isfinite(metrics["rpl"])
        ):
            metrics["rpl_per_trade"] = metrics["rpl"] / closed
        elif closed not in (0, None) or metrics["rpl"] is not None:
            logger.debug(
                "Skipping rpl_per_trade calculation for invalid inputs: closed=%s, rpl=%s",
                closed,
                metrics["rpl"],
            )

    def get_risk_metrics(self, pnl_metrics=None):
        """Get risk-related metrics.

        Args:
            pnl_metrics: Pre-computed PnL metrics dict (avoids recomputation)

        Returns:
            dict: Risk metrics dictionary
        """
        metrics = {
            "max_money_drawdown": None,
            "max_pct_drawdown": None,
            "calmar_ratio": None,
        }

        # Get from DrawDown analyzer
        drawdown = self._get_analyzer_result("drawdown")
        if drawdown:
            max_dd = drawdown.get("max", {})
            metrics["max_money_drawdown"] = max_dd.get("moneydown")
            metrics["max_pct_drawdown"] = max_dd.get("drawdown")

        # Calculate Calmar ratio
        if pnl_metrics is None:
            pnl_metrics = self.get_pnl_metrics()
        annual_return = pnl_metrics.get("annual_return")
        max_pct_drawdown = metrics.get("max_pct_drawdown")
        if annual_return is not None and max_pct_drawdown is not None:
            if (
                math.isfinite(annual_return)
                and math.isfinite(max_pct_drawdown)
                and max_pct_drawdown > 0
            ):
                # DrawDown supplies a non-negative magnitude; keep the return sign.
                metrics["calmar_ratio"] = annual_return / max_pct_drawdown
            else:
                logger.debug(
                    "Skipping calmar_ratio calculation for invalid inputs: annual_return=%s, max_pct_drawdown=%s",
                    annual_return,
                    max_pct_drawdown,
                )

        return metrics

    def get_trade_metrics(self):
        """Get trade statistics metrics.

        Returns:
            dict: Trade statistics dictionary
        """
        metrics = {
            "total_number_trades": 0,
            "trades_closed": 0,
            "trades_open": 0,
            "pnl_status": None,
            "trades_won": 0,
            "trades_lost": 0,
            "pct_winning": None,
            "pct_losing": None,
            "avg_money_winning": None,
            "avg_money_losing": None,
            "best_winning_trade": None,
            "worst_losing_trade": None,
            "avg_trade_duration": None,
        }

        trade_analysis = self._get_analyzer_result("tradeanalyzer")
        if trade_analysis:
            total = trade_analysis.get("total", {})
            metrics["total_number_trades"] = total.get("total", 0)
            metrics["trades_closed"] = total.get("closed", 0)
            metrics["trades_open"] = total.get("open", 0)
            pnl_status = trade_analysis.get("pnl_status")
            metrics["pnl_status"] = pnl_status

            won = trade_analysis.get("won", {})
            lost = trade_analysis.get("lost", {})

            incomplete = pnl_status == "PNL_INCOMPLETE"
            metrics["trades_won"] = (
                won.get("total", 0) if isinstance(won, Mapping) and not incomplete else None
            )
            metrics["trades_lost"] = (
                lost.get("total", 0) if isinstance(lost, Mapping) and not incomplete else None
            )

            # Win rate
            trades_closed = metrics["trades_closed"]
            trades_won = metrics["trades_won"]
            trades_lost = metrics["trades_lost"]
            if all(
                isinstance(value, (int, float)) and math.isfinite(value)
                for value in (trades_closed, trades_won, trades_lost)
            ):
                if trades_closed > 0:
                    metrics["pct_winning"] = 100 * trades_won / trades_closed
                    metrics["pct_losing"] = 100 * trades_lost / trades_closed
            else:
                logger.debug(
                    "Skipping trade win/loss percentage calculation for invalid counts: closed=%s, won=%s, lost=%s",
                    trades_closed,
                    trades_won,
                    trades_lost,
                )

            # Average profit/loss
            won_pnl = won.get("pnl", {}) if isinstance(won, Mapping) and not incomplete else {}
            lost_pnl = lost.get("pnl", {}) if isinstance(lost, Mapping) and not incomplete else {}
            if isinstance(won_pnl, Mapping):
                metrics["avg_money_winning"] = won_pnl.get("average")
                metrics["best_winning_trade"] = won_pnl.get("max")
            if isinstance(lost_pnl, Mapping):
                metrics["avg_money_losing"] = lost_pnl.get("average")
                metrics["worst_losing_trade"] = lost_pnl.get("max")

            # Average trade duration
            len_info = trade_analysis.get("len", {})
            if isinstance(len_info, dict) and not incomplete:
                metrics["avg_trade_duration"] = len_info.get("average")

        return metrics

    def get_kpi_metrics(self):
        """Get key performance indicators.

        Returns:
            dict: KPI metrics dictionary
        """
        metrics = {
            "sharpe_ratio": None,
            "sqn_score": None,
            "sqn_human": None,
            "sortino_ratio": None,
        }

        # Sharpe ratio
        sharpe = self._get_analyzer_result("sharperatio")
        if sharpe:
            metrics["sharpe_ratio"] = sharpe.get("sharperatio")

        # SQN
        sqn = self._get_analyzer_result("sqn")
        if sqn:
            sqn_score = sqn.get("sqn")
            metrics["sqn_score"] = sqn_score
            metrics["sqn_human"] = self.sqn_to_rating(sqn_score)

        # Sortino ratio
        sortino = self._get_analyzer_result("sortinoratio")
        if sortino:
            metrics["sortino_ratio"] = sortino.get("sortinoratio")

        return metrics

    def get_equity_curve(self):
        """Get equity curve data.

        Returns:
            tuple: (dates, values) Lists of dates and equity values
        """
        dates = []
        values = []

        # Try to get from Broker observer
        if hasattr(self.strategy, "observers"):
            for obs in self.strategy.observers:
                if obs.__class__.__name__ == "Broker":
                    if hasattr(obs.lines, "value"):
                        value_line = obs.lines.value
                        length = len(value_line)

                        # Observer lines follow the strategy clock, not data0.
                        if hasattr(self.strategy, "lines") and hasattr(
                            self.strategy.lines, "datetime"
                        ):
                            data = self.strategy.lines
                            from ..utils.date import num2date

                            # Correct indexing: from 1-length to 0
                            for i in range(length):
                                idx = 1 - length + i
                                try:
                                    dt_num = data.datetime[idx]
                                    dt = num2date(dt_num)
                                    value = value_line[idx]
                                    dates.append(dt)
                                    values.append(value)
                                except (AttributeError, IndexError, TypeError, ValueError) as e:
                                    logger.warning(
                                        "Failed to get equity data at idx %d: %s", idx, e
                                    )
                                    dates.clear()
                                    values.clear()
                                    break
                        break

        if not values:
            # Try to get from TimeReturn analyzer and calculate cumulative equity
            time_return = self._get_analyzer_result("timereturn")
            if time_return:
                start_cash = self._get_start_cash()
                if not isinstance(start_cash, (int, float)) or not math.isfinite(start_cash):
                    logger.warning("Strategy equity unavailable: starting cash is unknown")
                    return [], []
                cumulative_value = start_cash
                for dt, ret in sorted(time_return.items()):
                    if not isinstance(ret, (int, float)) or not math.isfinite(ret):
                        logger.warning("Strategy equity unavailable: invalid return at %s", dt)
                        return [], []

                    cumulative_value = cumulative_value * (1 + ret)
                    dates.append(dt)
                    values.append(cumulative_value)

        return dates, values

    def get_buynhold_curve(self):
        """Get buy-and-hold comparison curve.

        Returns:
            tuple: (dates, values) Lists of dates and buy-and-hold values
        """
        if not hasattr(self.strategy, "data"):
            return None, None

        data = self.strategy.data
        dates = []
        values: list = []

        try:
            length = len(data)
            if length == 0:
                return None, None

            # Get open price as buy-and-hold benchmark
            first_price = None

            from ..utils.date import num2date

            # Correct indexing: from 1-length to 0
            for i in range(length):
                idx = 1 - length + i
                try:
                    dt_num = data.datetime[idx]
                    dates.append(num2date(dt_num))

                    price = data.open[idx]
                    if not isinstance(price, (int, float)) or not math.isfinite(price):
                        logger.debug(
                            "Skipping invalid buy-and-hold price at idx %d: %s", idx, price
                        )
                        values.append(values[-1] if values else 100)
                        continue

                    if first_price is None and price > 0:
                        first_price = price

                    # Normalize to 100
                    values.append(100 * price / first_price if first_price else 100)
                except (AttributeError, IndexError, TypeError, ValueError, ZeroDivisionError) as e:
                    logger.warning("Failed to get benchmark data at idx %d: %s", idx, e)
        except (AttributeError, IndexError, TypeError, ValueError) as e:
            logger.warning("Failed to calculate benchmark curve: %s", e)

        return dates, values

    @staticmethod
    def _resolve_start_cash(value, default=100000):
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return default
        return value

    @staticmethod
    def _normalize_analyzer_name(value):
        return value.lower() if isinstance(value, str) else ""

    @staticmethod
    def sqn_to_rating(sqn_score):
        """Convert SQN score to human-readable rating.

        Reference: http://www.vantharp.com/tharp-concepts/sqn.asp

        Args:
            sqn_score: SQN score

        Returns:
            str: Human-readable rating
        """
        if sqn_score is None or not isinstance(sqn_score, (int, float)):
            return "N/A"

        # Python integers are always finite, and very large ones may overflow
        # when converted by math.isfinite. Only floats need the non-finite guard.
        if isinstance(sqn_score, float) and not math.isfinite(sqn_score):
            return "N/A"

        if sqn_score < 1.6:
            return "Poor"
        if sqn_score < 1.9:
            return "Below Average"
        if sqn_score < 2.4:
            return "Average"
        if sqn_score < 2.9:
            return "Good"
        if sqn_score < 5.0:
            return "Excellent"
        if sqn_score < 6.9:
            return "Superb"
        return "Holy Grail"

    def _get_start_cash(self):
        """Get starting cash."""
        if self._broker is None:
            return None
        try:
            return getattr(self._broker, "startingcash", None)
        except Exception as e:
            # Broker is a pluggable object that may raise any error type;
            # report generation must degrade gracefully (see edge-case tests).
            logger.warning("Failed to get starting cash: %s", e)
        return None

    def _get_end_value(self):
        """Get final portfolio value."""
        if self._broker is None:
            return None
        try:
            return self._broker.getvalue()
        except Exception as e:
            # Broker is a pluggable object that may raise any error type;
            # report generation must degrade gracefully (see edge-case tests).
            logger.warning("Failed to get end value: %s", e)
        return None

    def _get_backtest_days(self):
        """Get number of backtest days."""
        if not hasattr(self.strategy, "data"):
            return None

        data = self.strategy.data
        try:
            from ..utils.date import num2date

            length = len(data)
            if length < 2:
                return None

            # Correct indexing: 0 is current (last) bar, 1-length is first bar
            start_dt = num2date(data.datetime[1 - length])
            end_dt = num2date(data.datetime[0])

            delta = end_dt - start_dt
            return delta.days
        except (AttributeError, IndexError, TypeError, ValueError) as e:
            logger.warning("Failed to calculate backtest days: %s", e)
            return None

    def _get_analyzer_result(self, name):
        """Get analyzer result.

        Args:
            name: Analyzer name (case-insensitive)

        Returns:
            dict: Analyzer result, or None if not found
        """
        if self._analyzers is None:
            return None

        # Try to get directly by name
        name_lower = name.lower()

        # First pass: exact match on class name or _name attribute
        for analyzer in self._analyzers:
            analyzer_name = analyzer.__class__.__name__.lower()
            custom_name = self._normalize_analyzer_name(getattr(analyzer, "_name", ""))

            if analyzer_name == name_lower or custom_name == name_lower:
                try:
                    return analyzer.get_analysis()
                except (AttributeError, KeyError, TypeError, ValueError, IndexError) as e:
                    logger.warning("Failed to get analysis from %s: %s", analyzer_name, e)

        # Second pass: substring match (less precise, used as fallback)
        for analyzer in self._analyzers:
            analyzer_name = analyzer.__class__.__name__.lower()
            custom_name = self._normalize_analyzer_name(getattr(analyzer, "_name", ""))

            if name_lower in analyzer_name or name_lower in custom_name:
                try:
                    return analyzer.get_analysis()
                except (AttributeError, KeyError, TypeError, ValueError, IndexError) as e:
                    logger.warning("Failed to get analysis from %s: %s", analyzer_name, e)

        return None

    def get_strategy_info(self):
        """Get strategy information.

        Returns:
            dict: Strategy information dictionary
        """
        info = {
            "strategy_name": self.strategy.__class__.__name__,
            "params": {},
        }

        # Get strategy parameters
        if hasattr(self.strategy, "params"):
            params = self.strategy.params
            try:
                param_items = params.items()
            except (AttributeError, TypeError) as e:
                logger.warning("Failed to enumerate strategy parameters: %s", e)
                param_items = None

            if param_items is not None:
                info["params"] = {name: value for name, value in param_items if not callable(value)}
            else:
                for name in dir(params):
                    if not name.startswith("_"):
                        try:
                            value = getattr(params, name)
                            if not callable(value):
                                info["params"][name] = value
                        except (AttributeError, TypeError) as e:
                            logger.warning("Failed to get param '%s': %s", name, e)

        return info

    def get_data_info(self):
        """Get data information.

        Returns:
            dict: Data information dictionary
        """
        info = {
            "data_name": None,
            "start_date": None,
            "end_date": None,
            "bars": 0,
        }

        if not hasattr(self.strategy, "data"):
            return info

        data = self.strategy.data

        # Data name
        info["data_name"] = getattr(data, "_name", None) or "Data"

        try:
            from ..utils.date import num2date

            length = len(data)
            info["bars"] = length

            if length > 0:
                # Correct indexing: 0 is current (last) bar, 1-length is first bar
                info["start_date"] = num2date(data.datetime[1 - length])
                info["end_date"] = num2date(data.datetime[0])
        except (AttributeError, IndexError, TypeError, ValueError) as e:
            logger.warning("Failed to get data info: %s", e)

        return info
