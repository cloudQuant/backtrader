#!/usr/bin/env python
"""Trade Analyzer Module - Detailed trade statistics.

This module provides the TradeAnalyzer for calculating comprehensive
trade statistics including win/loss ratios, streaks, and PnL metrics.

Classes:
    TradeAnalyzer: Analyzer that calculates detailed trade statistics.

Example:
    >>> cerebro = bt.Cerebro()
    >>> cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='ta')
    >>> results = cerebro.run()
    >>> print(results[0].analyzers.ta.get_analysis())
"""

from ..analyzer import Analyzer
from ..utils import AutoDict, AutoOrderedDict
from ..utils.py3 import MAXINT


# Analyze trades
class TradeAnalyzer(Analyzer):
    """
    Provides statistics on closed trades (keeps also the count of open ones)

      - Total Open/Closed Trades

      - Streak Won/Lost Current/Longest

      - ProfitAndLoss Total/Average

      - Won/Lost Count/ Total PNL/ Average PNL / Max PNL

      - Long/Short Count/ Total PNL / Average PNL / Max PNL

          - Won/Lost Count/ Total PNL/ Average PNL / Max PNL

      - Length (bars in the market)

        - Total/Average/Max/Min

        - Won/Lost Total/Average/Max/Min

        - Long/Short Total/Average/Max/Min

          - Won/Lost Total/Average/Max/Min

    Note:

      The analyzer uses an autodict for the fields, which means that if no
      trades are executed, no statistics will be generated.

      In that case, there will be a single field/subfield in the dictionary
      returned by ``get_analysis``, namely:

        - Dictname['total']['total'] which will have a value of 0 (the field is
          also reachable with dot notation dictname.total.total
    """

    # rets is created in create_analysis(); declared here for typing only.
    rets: AutoOrderedDict

    # Create analysis
    def create_analysis(self):
        """Create the analysis result data structure.

        Initializes the AutoOrderedDict with a total counter set to zero.
        """
        self.rets = AutoOrderedDict()
        self.rets.total.total = 0

    # Stop
    def stop(self):
        """Finalize the analysis when backtest ends.

        Closes the results dictionary to prevent further modifications.
        """
        super().stop()
        if self.__dict__.get("_unknown_trade_economics", 0):
            self._mask_unknown_economics(self.rets)
        self.rets._close()

    def _mask_unknown_economics(self, result):
        # Win/loss and PnL aggregates would be incomplete; do not publish
        # arithmetic placeholders as statistics over all trades.
        result.pnl = None
        result.won = None
        result.lost = None
        result.long = None
        result.short = None
        result.streak = None
        # Unknown-economics closures bypass all per-trade aggregation,
        # including duration; a known-subset duration is not an all-trade one.
        result.len = None
        result.pnl_status = "PNL_INCOMPLETE"
        result.unknown_closed_trades = self._unknown_trade_economics

    def get_analysis(self):
        if not self.__dict__.get("_unknown_trade_economics", 0):
            return self.rets
        # Readers during a live run must see the same unavailable status,
        # while known trades can still update the underlying aggregates.
        from copy import deepcopy

        result = deepcopy(self.rets)
        result._open()
        self._mask_unknown_economics(result)
        result._close()
        return result

    # Trade notification
    def notify_trade(self, trade):
        """Process trade notifications to build detailed statistics.

        Updates all trade statistics including win/loss counts, streaks,
        PnL metrics, and trade duration for both long and short positions.

        Args:
            trade: The trade object with status and PnL information.
        """
        # If trade just opened
        if trade.justopened:
            # Trade just opened
            self.rets.total.total += 1
            self.rets.total.open += 1
        # If trade is closed
        elif trade.status == trade.Closed:
            from ..utils.trade_economics import availability

            if not all(availability(trade)) or trade.pnlcomm is None or trade.pnl is None:
                self.rets.total.open -= 1
                self.rets.total.closed += 1
                affected = self.__dict__.setdefault("_unknown_trade_refs", set())
                affected.add(trade.ref)
                self._unknown_trade_economics = len(affected)
                return
            self._on_trade_closed(trade)

    def _on_trade_closed(self, trade):
        """Update all closed-trade statistics (streak / pnl / won-lost /
        long-short / length) for a single closed trade.

        Extracted verbatim from notify_trade's Closed branch to keep that
        dispatcher trivial; no behavior change. Split into per-category
        helpers (streak / pnl / won-lost / long-short / length) to reduce
        complexity; the computation order and shared ``res``/``trades``
        state are preserved exactly.
        """
        trades = self.rets

        res = AutoDict()
        # Trade just closed
        # Profit
        res.won = int(trade.pnlcomm >= 0.0)
        # Loss
        res.lost = int(not res.won)
        # Long position
        res.tlong = trade.long
        # Short position
        res.tshort = not trade.long
        # Opened trade
        trades.total.open -= 1
        # Closed trade
        trades.total.closed += 1

        # Remember how this trade was bucketed so a later fee-only correction
        # (iteration 60, F5) can adjust the same buckets.
        self.__dict__.setdefault("_closed_buckets", {})[trade.ref] = (
            bool(res.won),
            bool(res.tlong),
        )

        self._update_streak(trades, res)
        self._update_gross_net_pnl(trades, trade)
        self._update_won_lost(trades, trade, res)
        self._update_long_short(trades, trade, res)
        self._update_length(trades, trade)
        self._update_length_won_lost(trades, trade, res)
        self._update_length_long_short(trades, trade, res)

    def evict_archived_trade_refs(self, trade_refs) -> int:
        """Evict archived closed trade refs with no pending fee corrections in archive mode."""
        buckets = self.__dict__.get("_closed_buckets")
        unknown_refs = self.__dict__.get("_unknown_trade_refs")
        evicted = 0
        for tref in trade_refs:
            if buckets is not None and tref in buckets:
                buckets.pop(tref, None)
                evicted += 1
            if unknown_refs is not None and tref in unknown_refs:
                unknown_refs.discard(tref)
        return evicted

    def notify_fee_correction(self, order, trade, delta, currency):
        """Apply a late provider fee (iteration 60, F5) to closed-trade stats.

        ``trade`` already carries the corrected ``commission``/``pnlcomm``.
        Net pnl totals and averages of the buckets the trade was counted in
        are reduced by ``delta``. Gross pnl, lengths, streaks and bucket
        maxima are not recomputed. A correction that would move the trade
        from won to lost (or back) is not re-bucketed silently: it is counted
        in ``fee_corrections.reclassification_pending``. Corrections for
        trades that are still open need nothing here; they are counted when
        the trade closes with its corrected ``pnlcomm``.
        """
        if trade is not None:
            from ..utils.trade_economics import availability

            if not all(availability(trade)) or trade.pnlcomm is None:
                affected = self.__dict__.setdefault("_unknown_trade_refs", set())
                if trade.ref not in affected:
                    affected.add(trade.ref)
                    self._unknown_trade_economics = len(affected)
                return
        if trade is None or delta == 0.0:
            return
        bucket = self.__dict__.get("_closed_buckets", {}).get(trade.ref)
        if bucket is None:
            return
        won, is_long = bucket
        trades = self.rets
        fixes = trades.fee_corrections
        fixes.count = (fixes.count or 0) + 1
        fixes.total = (fixes.total or 0.0) + delta
        if currency is not None:
            fixes.currencies = tuple(sorted(set(fixes.currencies or ()) | {str(currency)}))
        closed = trades.total.closed or 1
        trades.pnl.net.total -= delta
        trades.pnl.net.average = trades.pnl.net.total / closed
        wlname = "won" if won else "lost"
        trwl = trades[wlname]
        trwl.pnl.total -= delta
        trwl.pnl.average = trwl.pnl.total / (trwl.total or 1.0)
        trls = trades["long" if is_long else "short"]
        trls.pnl.total -= delta
        trls.pnl.average = trls.pnl.total / (trls.total or 1.0)
        trls.pnl[wlname].total -= delta
        trls.pnl[wlname].average = trls.pnl[wlname].total / (trls[wlname] or 1.0)
        if won != (trade.pnlcomm >= 0.0):
            fixes.reclassification_pending = (fixes.reclassification_pending or 0) + 1

    @staticmethod
    def _update_streak(trades, res):
        """Streak: consecutive win and loss counts."""
        for wlname in ["won", "lost"]:
            # Current win/loss status
            wl = res[wlname]
            # Current consecutive win or loss count
            trades.streak[wlname].current *= wl
            trades.streak[wlname].current += wl
            # Get maximum consecutive win or loss count
            ls = trades.streak[wlname].longest or 0
            # Recalculate
            trades.streak[wlname].longest = max(ls, trades.streak[wlname].current)

    @staticmethod
    def _update_gross_net_pnl(trades, trade):
        """Aggregate gross/net total and average trade pnl."""
        # Trade profit/loss
        trpnl = trades.pnl
        # Total trade profit/loss
        trpnl.gross.total += trade.pnl
        # Average profit/loss
        trpnl.gross.average = trades.pnl.gross.total / trades.total.closed
        # Net trade profit/loss
        trpnl.net.total += trade.pnlcomm
        # Average net profit/loss
        trpnl.net.average = trades.pnl.net.total / trades.total.closed

    @staticmethod
    def _update_won_lost(trades, trade, res):
        """Won/Lost statistics: counts and pnl per win/loss bucket."""
        for wlname in ["won", "lost"]:
            # Current win/loss
            wl = res[wlname]
            # Historical win/loss
            trwl = trades[wlname]
            # Win/loss count
            trwl.total += wl  # won.total / lost.total
            # Total and average profit/loss
            trwlpnl = trwl.pnl
            pnlcomm = trade.pnlcomm * wl

            trwlpnl.total += pnlcomm
            trwlpnl.average = trwlpnl.total / (trwl.total or 1.0)
            # Maximum profit or minimum loss (largest losing trade)
            wm = trwlpnl.max or 0.0
            func = max if wlname == "won" else min
            trwlpnl.max = func(wm, pnlcomm)

    @staticmethod
    def _update_long_short(trades, trade, res):
        """Long/Short statistics: counts and pnl per direction and win/loss."""
        for tname in ["long", "short"]:
            # Long and short
            trls = trades[tname]
            # Current trade's long and short
            ls = res["t" + tname]
            # Calculate long and short counts
            trls.total += ls  # long.total / short.total
            # Calculate total pnl for long and short
            trls.pnl.total += trade.pnlcomm * ls
            # Calculate average profit for long and short
            trls.pnl.average = trls.pnl.total / (trls.total or 1.0)
            # Analyze win/loss status for long and short
            for wlname in ["won", "lost"]:
                wl = res[wlname]
                pnlcomm = trade.pnlcomm * wl * ls

                trls[wlname] += wl * ls  # long.won / short.won

                trls.pnl[wlname].total += pnlcomm
                trls.pnl[wlname].average = trls.pnl[wlname].total / (trls[wlname] or 1.0)

                wm = trls.pnl[wlname].max or 0.0
                func = max if wlname == "won" else min
                trls.pnl[wlname].max = func(wm, pnlcomm)

    @staticmethod
    def _update_length(trades, trade):
        """Length: total/average/max/min bars across all closed trades."""
        # Number of bars occupied by trade
        trades.len.total += trade.barlen
        # Average number of bars per trade
        trades.len.average = trades.len.total / trades.total.closed
        # Maximum number of bars occupied by trade
        ml = trades.len.max or 0
        trades.len.max = max(ml, trade.barlen)
        # Minimum number of bars occupied by trade
        ml = trades.len.min or MAXINT
        trades.len.min = min(ml, trade.barlen)

    @staticmethod
    def _update_length_won_lost(trades, trade, res):
        """Length split by win/loss bucket."""
        # Number of bars for winning/losing trades, similar to above but separated by profit and loss
        for wlname in ["won", "lost"]:
            trwl = trades.len[wlname]
            wl = res[wlname]

            trwl.total += trade.barlen * wl
            trwl.average = trwl.total / (trades[wlname].total or 1.0)

            m = trwl.max or 0
            trwl.max = max(m, trade.barlen * wl)
            if trade.barlen * wl:
                m = trwl.min or MAXINT
                trwl.min = min(m, trade.barlen * wl)

    @staticmethod
    def _update_length_long_short(trades, trade, res):
        """Length split by direction and win/loss bucket."""
        # Distinguish long and short lengths
        for lsname in ["long", "short"]:
            trls = trades.len[lsname]  # trades.len.long
            ls = res["t" + lsname]  # tlong/tshort

            barlen = trade.barlen * ls

            trls.total += barlen  # trades.len.long.total
            total_ls = trades[lsname].total  # trades.long.total
            trls.average = trls.total / (total_ls or 1.0)

            # max/min
            m = trls.max or 0
            trls.max = max(m, barlen)
            m = trls.min or MAXINT
            trls.min = min(m, barlen or m)
            # Distinguish winning and losing lengths for long and short
            for wlname in ["won", "lost"]:
                wl = res[wlname]  # won/lost

                barlen2 = trade.barlen * ls * wl

                trls_wl = trls[wlname]  # trades.len.long.won
                trls_wl.total += barlen2  # trades.len.long.won.total

                trls_wl.average = trls_wl.total / (trades[lsname][wlname] or 1.0)

                # max/min
                m = trls_wl.max or 0
                trls_wl.max = max(m, barlen2)
                m = trls_wl.min or MAXINT
                trls_wl.min = min(m, barlen2 or m)
