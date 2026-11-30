"""UNIT/FAKE: account-book claims follow their session or Broker lifecycle."""

from types import SimpleNamespace
import gc
import math
import threading
import weakref

import pytest

from backtrader.account_book import (
    ServiceStrategyAccountBookError,
    bind_account_book,
    is_unavailable_account_book,
    unbind_account_book,
)
from backtrader.analyzers._strategy_scope import (
    cash_value,
    notified_cash,
    notified_value,
    portfolio_observation,
    portfolio_value,
)
from backtrader.brokers.btapibroker._broker_account_reads import (
    bind_direct_strategy_account_book,
    capture_direct_strategy_book_claims,
    release_direct_strategy_book_claims,
)
from backtrader.brokers.btapibroker._broker_lifecycle import stop
from bt_api_runtime.backtrader_sessions.execution import ServiceExecutionSession
from backtrader.observers._strategy_scope import cash_value as observer_cash_value, observe
from backtrader.sizer import Sizer
from backtrader.strategy import Strategy


class _FinancialBroker(SimpleNamespace):
    def getcash(self):
        return 999

    def getvalue(self, *args, **kwargs):
        return 999

    def getcommissioninfo(self, data):
        return SimpleNamespace(stocklike=True)

    def getposition(self, *args, **kwargs):
        pytest.fail("strategy-scoped operation read account-wide position")


class _CashSizer(Sizer):
    def _getsizing(self, comminfo, cash, data, isbuy):
        return cash


class _CashlessSizer(_CashSizer):
    uses_account_cash = False


class _Book:
    def getcash(self, **kwargs):
        return 7

    def getvalue(self):
        return 7

    def getposition(self, data):
        return SimpleNamespace(size=7)

    def snapshot(self):
        return SimpleNamespace(financial_available=True, cash_by_currency={"USD": 7})

    def close(self):
        pytest.fail("borrowed view was closed")


def _assert_retired_reads_fail_closed(strategy):
    retired = vars(strategy).get("account_book")
    assert is_unavailable_account_book(retired)
    for read in (
        lambda: cash_value(strategy),
        lambda: portfolio_value(strategy),
        lambda: strategy.get_strategy_cash(),
        lambda: strategy.get_strategy_value(),
        lambda: strategy.get_strategy_position(data=object()),
    ):
        with pytest.raises(
            ServiceStrategyAccountBookError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"
        ):
            read()
    sizer = _CashSizer()
    sizer.set(strategy, strategy.broker)
    with pytest.raises(ValueError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"):
        sizer.getsizing(None, True)
    with pytest.raises(ValueError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"):
        strategy._strategy_valuation(retired, object())
    observer = SimpleNamespace(_owner=strategy)
    assert math.isnan(observe(observer, "cash", observer_cash_value, strategy))
    assert observer._strategy_financial_unavailable["cash"] == "STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"
    assert math.isnan(notified_cash(strategy, 999))
    assert math.isnan(notified_value(strategy, 999, 999))
    assert math.isnan(portfolio_observation(strategy))


def _strategy(broker):
    strategy = object.__new__(Strategy)
    strategy.broker = broker
    strategy.p = SimpleNamespace(strategy_ref="s", account_ref="a")
    return strategy


def _session(broker, view):
    session = object.__new__(ServiceExecutionSession)
    session._creator_thread_id = threading.get_ident()
    session._run_attempted = False
    session._state = "running"
    session._broker = broker
    session._account_book_route_views = {("s", "a"): view}
    session._bound_strategy_views = {}
    session._strategy_route_owners = {}
    return session


@pytest.mark.parametrize("fail", [False, True])
def test_session_run_releases_only_its_view_after_run(monkeypatch, fail):
    broker = _FinancialBroker()
    strategy = _strategy(broker)
    view = _Book()
    session = _session(broker, view)

    def run(self, cerebro, **kwargs):
        self._run_attempted = True
        self.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
        assert strategy.account_book is view
        assert cash_value(strategy) == 7
        sizer = _CashSizer()
        sizer.set(strategy, broker)
        assert sizer.getsizing(None, True) == 7
        if fail:
            raise ValueError("run failed")
        return "done"

    monkeypatch.setattr(ServiceExecutionSession, "_run", run)
    if fail:
        with pytest.raises(ValueError, match="run failed"):
            session.run(object())
    else:
        assert session.run(object()) == "done"
    _assert_retired_reads_fail_closed(strategy)
    assert session._bound_strategy_views == {}
    session._release_strategy_account_books()
    _assert_retired_reads_fail_closed(strategy)


@pytest.mark.parametrize("failure", [None, "strategy", "close"])
def test_session_actual_run_finally_releases_binding(monkeypatch, failure):
    import bt_api_py.service_execution_assembly as sdk_assembly
    import backtrader.brokers.btapibroker.service_refresh_loop as refresh

    broker = _FinancialBroker()
    strategy = _strategy(broker)
    view = _Book()
    session = _session(broker, view)
    events = []
    broker.attach_service_execution_session = lambda value: events.append("attach")
    broker.stop = lambda: events.append("stop")
    store = SimpleNamespace(is_connected=False, attach_managed_execution_adapter=lambda value: None)

    def close():
        events.append("close")
        if failure == "close":
            raise RuntimeError("runtime close uncertain")

    assembly = SimpleNamespace(
        start=lambda: SimpleNamespace(strategy_ref="s", account_ref="a"),
        close=close,
        close_attempted=True,
        runtime_facts=(),
        close_errors=(),
    )
    for key, value in {
        "assembly": assembly,
        "adapter": object(),
        "_owned_runtimes": (),
        "_service_execution_group_adapter": None,
        "recovery_flow": None,
        "_broker_stop_errors": [],
        "_broker_stop_attempted": False,
        "_recovery_consumer_lease_acquired": False,
        "_runtime_close_attempted": False,
        "_refresh_interval_seconds": 1.0,
        "_max_refresh_interval_seconds": 1.0,
        "_backoff_factor": 2.0,
        "_limit": 1,
        "_monotonic_clock": lambda: 0,
    }.items():
        setattr(session, key, value)
    monkeypatch.setattr(session, "_preflight", lambda cerebro, kwargs: (broker, store))
    monkeypatch.setattr(session, "_claim_runtime_ownership", lambda: None)
    monkeypatch.setattr(session, "_validate_strategy_account_book_routes", lambda: None)
    monkeypatch.setattr(refresh, "ManagedOrderRefreshLoop", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        sdk_assembly,
        "summarize_runtime_facts",
        lambda *args: SimpleNamespace(
            states=("close_failed" if failure == "close" else "closed",),
            primary_state="close_failed" if failure == "close" else "closed",
            unregister_uncertainties=0,
            cleanup_failures=0,
        ),
    )

    def run_strategy(**kwargs):
        session.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
        if failure == "strategy":
            raise ValueError("strategy failed")
        return [strategy]

    cerebro = SimpleNamespace(datas=[object()], run=run_strategy)
    if failure == "strategy":
        with pytest.raises(ValueError, match="strategy failed"):
            session.run(cerebro)
    elif failure == "close":
        with pytest.raises(RuntimeError, match="runtime close uncertain"):
            session.run(cerebro)
    else:
        assert session.run(cerebro) == [strategy]
    assert events == ["attach", "stop", "close"]
    _assert_retired_reads_fail_closed(strategy)
    assert session.state == ("close_failed" if failure == "close" else "closed")
    assert session.assembly is assembly


def test_borrowed_view_is_not_cleared_or_closed():
    broker = object()
    strategy = _strategy(broker)
    view = SimpleNamespace(close=lambda: pytest.fail("borrowed view was closed"))
    strategy.account_book = view
    session = _session(broker, view)
    session.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
    session._release_strategy_account_books()
    assert strategy.account_book is view


def test_reentrant_or_repeated_session_run_does_not_release_active_binding():
    broker = object()
    strategy = _strategy(broker)
    view = object()
    session = _session(broker, view)
    session.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
    session._run_attempted = True
    with pytest.raises(RuntimeError, match="SESSION_ALREADY_USED"):
        session.run(object())
    assert strategy.account_book is view
    session._release_strategy_account_books()


def test_old_session_cannot_clear_new_owner_even_for_same_view():
    broker = _FinancialBroker()
    strategy = _strategy(broker)
    view = _Book()
    old = _session(broker, view)
    new = _session(broker, view)
    old.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
    assert unbind_account_book(strategy, view, owner=old)
    _assert_retired_reads_fail_closed(strategy)
    with pytest.raises(RuntimeError, match="STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND"):
        bind_account_book(strategy, view)
    new.bind_strategy_account_book(strategy, strategy_ref="s", account_ref="a")
    old._release_strategy_account_books()
    assert strategy.account_book is view
    assert cash_value(strategy) == 7
    new._release_strategy_account_books()
    _assert_retired_reads_fail_closed(strategy)


def test_other_active_owner_cannot_adopt_same_view():
    strategy = _strategy(object())
    view = object()
    bind_account_book(strategy, view, owner=object())
    with pytest.raises(RuntimeError, match="STRATEGY_ACCOUNT_BOOK_ALREADY_BOUND"):
        bind_account_book(strategy, view, owner=object())


def test_zero_target_uses_strategy_position_and_refuses_retired_book():
    broker = _FinancialBroker()
    strategy = _strategy(broker)
    book, owner = _Book(), object()
    bind_account_book(strategy, book, owner=owner)
    data = object()
    closed = object()
    strategy.close = lambda **kwargs: closed
    assert strategy.order_target_value(data=data, target=0) is closed
    assert strategy.order_target_percent(data=data, target=0) is closed
    assert unbind_account_book(strategy, book, owner=owner)
    with pytest.raises(ServiceStrategyAccountBookError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"):
        strategy.order_target_value(data=data, target=0)
    with pytest.raises(ServiceStrategyAccountBookError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"):
        strategy.order_target_percent(data=data, target=0)


def test_cashless_sizer_never_reads_broker_cash_for_bound_or_retired_strategy():
    from backtrader.sizers.fixedsize import FixedSize

    broker = _FinancialBroker()
    strategy = _strategy(broker)
    sizer = _CashlessSizer()
    sizer.set(strategy, broker)
    fixed = FixedSize(stake=3)
    fixed.set(strategy, broker)
    assert sizer.getsizing(None, True) == 999  # ordinary unbound behavior

    book, owner = _Book(), object()
    bind_account_book(strategy, book, owner=owner)
    broker.getcash = lambda: pytest.fail("bound strategy read account-wide cash")
    assert math.isnan(sizer.getsizing(None, True))
    assert fixed.getsizing(None, True) == 3
    assert unbind_account_book(strategy, book, owner=owner)
    assert math.isnan(sizer.getsizing(None, True))
    assert fixed.getsizing(None, True) == 3


@pytest.mark.parametrize("fail", [False, True])
def test_direct_broker_stop_releases_binding_even_after_stop_error(fail):
    def stop_direct():
        if fail:
            raise ValueError("stop failed")
        return "stopped"

    broker = _FinancialBroker(
        _service_execution_session=None,
        _is_market_data_only=lambda: False,
        _direct_owns_stop=lambda: True,
        _direct_stop=stop_direct,
    )
    ledger = SimpleNamespace(close=lambda: pytest.fail("retained ledger was closed"))
    broker._direct_strategy_ledger = ledger
    strategy = _strategy(broker)
    reader = SimpleNamespace(
        strategy_ref="s",
        account_ref="a",
        snapshot=lambda: None,
        close=lambda: pytest.fail("borrowed reader was closed"),
    )
    view = bind_direct_strategy_account_book(broker, strategy, reader)
    assert strategy.account_book is view
    if fail:
        with pytest.raises(ValueError, match="stop failed"):
            stop(broker)
    else:
        assert stop(broker) == "stopped"
    _assert_retired_reads_fail_closed(strategy)
    assert broker._direct_strategy_books == {}
    assert broker._direct_strategy_ledger is ledger
    retired = strategy.account_book
    if fail:
        with pytest.raises(ValueError, match="stop failed"):
            stop(broker)
    else:
        assert stop(broker) == "stopped"
    assert strategy.account_book is retired
    _assert_retired_reads_fail_closed(strategy)
    new_view = bind_direct_strategy_account_book(broker, strategy, reader)
    assert strategy.account_book is new_view


def test_old_direct_stop_snapshot_does_not_release_new_run():
    broker = SimpleNamespace(_service_execution_session=None)
    strategy = _strategy(broker)
    reader = SimpleNamespace(strategy_ref="s", account_ref="a", snapshot=lambda: None)
    old_view = bind_direct_strategy_account_book(broker, strategy, reader)
    old_claims = capture_direct_strategy_book_claims(broker)
    release_direct_strategy_book_claims(broker, old_claims)
    new_view = bind_direct_strategy_account_book(broker, strategy, reader)
    release_direct_strategy_book_claims(broker, old_claims)
    assert new_view is not old_view
    assert strategy.account_book is new_view


def test_ledger_survives_while_broker_releases_strategy_reference():
    broker = SimpleNamespace(
        _service_execution_session=None,
        _is_market_data_only=lambda: False,
        _direct_owns_stop=lambda: True,
        _direct_stop=lambda: None,
    )
    ledger = object()
    broker._direct_strategy_ledger = ledger
    strategy = _strategy(broker)
    strategy_ref = weakref.ref(strategy)
    reader = SimpleNamespace(strategy_ref="s", account_ref="a", snapshot=lambda: None)
    bind_direct_strategy_account_book(broker, strategy, reader)
    stop(broker)
    del strategy
    gc.collect()
    assert strategy_ref() is None
    assert broker._direct_strategy_ledger is ledger


def test_cleanup_failure_does_not_mask_primary_failures(monkeypatch):
    import backtrader.brokers.btapibroker._broker_account_reads as reads

    def broken_cleanup(*args):
        raise RuntimeError("cleanup failure")

    def fail_stop():
        raise ValueError("primary stop failure")

    broker = SimpleNamespace(
        _is_market_data_only=lambda: False,
        _direct_owns_stop=lambda: True,
        _direct_stop=fail_stop,
    )
    monkeypatch.setattr(reads, "release_direct_strategy_book_claims", broken_cleanup)
    with pytest.raises(ValueError, match="primary stop failure"):
        stop(broker)

    session = _session(object(), object())
    monkeypatch.setattr(session, "_release_strategy_account_books", broken_cleanup)
    monkeypatch.setattr(session, "_run", lambda *args, **kwargs: fail_stop())
    with pytest.raises(ValueError, match="primary stop failure"):
        session.run(object())
