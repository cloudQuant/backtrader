"""Focused regressions for iteration 78 bar broker accounting and matching."""

import pandas as pd
import pytest

import backtrader as bt
from backtrader.comminfo import ComminfoFuturesInverse, CommInfoBase
from backtrader.commissions.option_premium import OptionPremiumCommInfo


def feed(rows):
    frame = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    frame["volume"] = 100
    frame.index = pd.date_range("2020-01-01", periods=len(frame))
    return bt.feeds.PandasData(dataname=frame)


def run(rows, strategy, *, broker=None, comminfo=None):
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(feed(rows))
    if broker is not None:
        cerebro.setbroker(broker)
    cerebro.broker.setcash(10000)
    if comminfo is not None:
        cerebro.broker.addcommissioninfo(comminfo)
    cerebro.addstrategy(strategy)
    return cerebro.run(runonce=False)[0]


@pytest.mark.parametrize("stake,tranches", [(100, 1), (100, 4), (103, 4)])
def test_fixed_size_setter_keeps_total_stake(stake, tranches):
    size = bt.sizers.FixedSize(stake=stake, tranches=tranches)
    before = size._getsizing(None, None, None, True)
    size.setsizing(stake)
    assert size._getsizing(None, None, None, True) == before == stake // tranches


@pytest.mark.parametrize("side,stop,limit", [("buy", 100, 102), ("sell", 100, 98)])
@pytest.mark.parametrize("trail", [{"trailamount": 5}, {"trailpercent": 0.05}])
def test_trailing_limit_keeps_signed_offset(side, stop, limit, trail):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = getattr(self, side)(
                    size=1, exectype=bt.Order.StopTrailLimit, price=stop, plimit=limit, **trail
                )
                self.initial = self.order.created.pricelimit - self.order.created.price
                self.order.trailadjust(90 if side == "buy" else 110)
                self.after = self.order.created.pricelimit - self.order.created.price

    result = run([(100, 100, 100, 100)] * 2, Strategy)
    assert result.initial == pytest.approx(limit - stop)
    assert result.after == pytest.approx(limit - stop)


@pytest.mark.parametrize("buy", [True, False])
@pytest.mark.parametrize("slip_out", [False, True])
@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("gap", [False, True])
def test_stop_limit_never_fills_through_limit(buy, slip_out, fixed, gap):
    order_kwargs = dict(exectype=bt.Order.StopLimit, price=100, plimit=101 if buy else 99)

    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = (self.buy if buy else self.sell)(size=1, **order_kwargs)

    broker = bt.brokers.BackBroker()
    kwargs = dict(slip_open=True, slip_match=True, slip_limit=True, slip_out=slip_out)
    if fixed:
        broker.set_slippage_fixed(5, **kwargs)
    else:
        broker.set_slippage_perc(0.05, **kwargs)
    open_ = 100 if gap else (95 if buy else 105)
    bar = (open_, 110, 90, 105 if buy else 95)
    result = run([(100, 100, 100, 100), bar, bar], Strategy, broker=broker)
    assert result.order.status == bt.Order.Completed
    assert result.order.executed.price <= 101 if buy else result.order.executed.price >= 99
    if not slip_out:
        assert 90 <= result.order.executed.price <= 110


@pytest.mark.parametrize("buy", [True, False])
@pytest.mark.parametrize("trail", [False, True])
def test_triggered_stop_remainder_executes_after_price_recedes(buy, trail):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                args = dict(
                    exectype=bt.Order.StopTrail if trail else bt.Order.Stop, price=100, size=2
                )
                if trail:
                    args["trailamount"] = 1
                    args["price"] = 99 if buy else 101
                self.order = (self.buy if buy else self.sell)(**args)

    broker = bt.brokers.BackBroker(filler=lambda order, price, ago: 1)
    after = (90, 92, 89, 90) if buy else (110, 111, 108, 110)
    result = run([(100, 100, 100, 100), (100, 102, 98, 100), after, after], Strategy, broker=broker)
    assert result.order.triggered
    assert result.order.status == bt.Order.Completed
    assert abs(result.order.executed.size) == 2


def test_sell_limit_slippage_obeys_bar_low():
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.sell(size=1, exectype=bt.Order.Limit, price=90)

    broker = bt.brokers.BackBroker()
    broker.set_slippage_fixed(5, slip_open=True, slip_out=False)
    result = run([(100, 100, 100, 100), (100, 102, 99, 100)], Strategy, broker=broker)
    assert result.order.executed.price == 99


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("add_and_reduce", [False, True])
def test_inverse_equity_matches_trade_pnl(short, add_and_reduce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.closed_pnl = 0

        def next(self):
            n = len(self)
            buy, sell = (self.sell, self.buy) if short else (self.buy, self.sell)
            if n == 1:
                buy(size=1)
            if add_and_reduce and n == 2:
                buy(size=1)
            if add_and_reduce and n == 3:
                sell(size=1)
            if n == 4:
                sell(size=1)

        def notify_trade(self, trade):
            if trade.isclosed:
                self.closed_pnl += trade.pnlcomm

    prices = [100, 100, 110, 120, 130, 130]
    rows = [(p, p, p, p) for p in prices]
    info = ComminfoFuturesInverse(mult=100, margin=0.1)
    result = run(rows, Strategy, comminfo=info)
    assert result.position.size == 0
    assert result.broker.getcash() - 10000 == pytest.approx(result.closed_pnl)


class LocalOption(OptionPremiumCommInfo):
    def __init__(self):
        CommInfoBase.__init__(self, mult=10, stocklike=True, commtype=CommInfoBase.COMM_FIXED)

    def _fee_pair(self, role):
        return 0.0, 0.0


@pytest.mark.parametrize("shortcash", [False, True])
@pytest.mark.parametrize("checksubmit", [False, True])
def test_unreserved_option_seller_rejected(shortcash, checksubmit):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.sell(size=1)

    broker = bt.brokers.BackBroker(shortcash=shortcash, checksubmit=checksubmit)
    result = run([(5, 5, 5, 5)] * 3, Strategy, broker=broker, comminfo=LocalOption())
    assert result.order.status == bt.Order.Margin
    assert result.position.size == 0
    assert result.broker.getcash() == 10000


@pytest.mark.parametrize("shortcash", [False, True])
def test_option_long_can_open_and_close(shortcash):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=1)
            if len(self) == 2:
                self.sell(size=1)

    broker = bt.brokers.BackBroker(shortcash=shortcash)
    result = run([(5, 5, 5, 5)] * 4, Strategy, broker=broker, comminfo=LocalOption())
    assert result.position.size == 0
    assert result.broker.getcash() == 10000


@pytest.mark.parametrize("buy", [False, True])
def test_limit_slippage_without_matching_stays_pending(buy):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                action = self.buy if buy else self.sell
                self.order = action(
                    size=1, exectype=bt.Order.StopLimit, price=100, plimit=101 if buy else 99
                )

    broker = bt.brokers.BackBroker()
    broker.set_slippage_fixed(5, slip_match=False, slip_limit=False, slip_out=True)
    result = run([(100, 100, 100, 100), (100, 110, 90, 100)], Strategy, broker=broker)
    assert result.order.triggered
    assert result.order.executed.size == 0
    assert result.order.alive()


def test_triggered_stop_does_not_use_cheat_on_close_creation_price():
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.buy(size=2, exectype=bt.Order.Stop, price=100)

    broker = bt.brokers.BackBroker(filler=lambda order, price, ago: 1, coc=True)
    result = run([(90, 90, 90, 90), (99, 101, 98, 100), (92, 93, 91, 92)], Strategy, broker=broker)
    assert result.order.status == bt.Order.Completed
    assert result.order.executed.price == 96  # trigger 100, then next open 92


@pytest.mark.parametrize("shortcash", [False, True])
@pytest.mark.parametrize("checksubmit", [False, True])
def test_dual_side_unreserved_option_seller_rejected(shortcash, checksubmit):
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.sell(size=1, position_side="short", offset="open")

    broker = bt.brokers.BackBroker(
        position_mode="dual_side", shortcash=shortcash, checksubmit=checksubmit
    )
    result = run([(5, 5, 5, 5)] * 3, Strategy, broker=broker, comminfo=LocalOption())
    assert result.order.status == bt.Order.Margin
    assert result.position.size == 0
    assert result.broker.getcash() == 10000


def test_stop_trigger_persists_when_first_slippage_does_not_fill():
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.buy(size=1, exectype=bt.Order.Stop, price=100)

    broker = bt.brokers.BackBroker()
    broker.set_slippage_fixed(5, slip_open=True, slip_match=False)
    result = run(
        [(90, 90, 90, 90), (99, 100.5, 98, 100), (90, 96, 89, 95)], Strategy, broker=broker
    )
    assert result.order.triggered
    assert result.order.status == bt.Order.Completed
    assert result.order.executed.price == 95


def test_triggered_trailing_limit_does_not_move_while_waiting():
    class Strategy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.order = self.buy(
                    size=1, exectype=bt.Order.StopTrailLimit, price=100, plimit=98, trailamount=5
                )
            elif len(self) == 2:
                self.stop_on_trigger = self.order.created.price
                self.limit_on_trigger = self.order.created.pricelimit
            elif len(self) == 3:
                self.stop_after = self.order.created.price
                self.limit_after = self.order.created.pricelimit

    result = run([(100, 100, 100, 100), (104, 106, 104, 106), (110, 112, 108, 110)], Strategy)
    assert result.order.triggered and result.order.alive()
    assert result.stop_after == result.stop_on_trigger == 105
    assert result.limit_after == result.limit_on_trigger == 103


@pytest.mark.parametrize("short", [False, True])
def test_inverse_dual_side_cash_matches_round_trip(short):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.pnl = 0

        def next(self):
            side = "short" if short else "long"
            if len(self) == 1:
                (self.sell if short else self.buy)(size=1, position_side=side, offset="open")
            elif len(self) == 3:
                (self.buy if short else self.sell)(size=1, position_side=side, offset="close")

        def notify_trade(self, trade):
            if trade.isclosed:
                self.pnl += trade.pnlcomm

    broker = bt.brokers.BackBroker(position_mode="dual_side")
    prices = [100, 100, 110, 120, 120]
    result = run(
        [(p, p, p, p) for p in prices],
        Strategy,
        broker=broker,
        comminfo=ComminfoFuturesInverse(mult=100, margin=0.1),
    )
    assert result.broker.getcash() - 10000 == pytest.approx(result.pnl)
    assert result.broker.getcash() - 10000 == pytest.approx(-20 if short else 20)
