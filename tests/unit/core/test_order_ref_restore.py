"""Local order references and restoration share one process-local lock."""

import itertools
import os
import subprocess
import sys
import threading

import pytest

from backtrader.order import BuyOrder, OrderBase, OrderRefError, restore_order_ref_basis


@pytest.fixture
def fresh_refs(monkeypatch):
    monkeypatch.setattr(OrderBase, "refbasis", itertools.count(1))


def _order():
    return BuyOrder(size=1, price=10, simulated=True)


def test_restore_advances_and_never_rewinds_existing_counter(fresh_refs):
    assert restore_order_ref_basis(50) == 51
    assert _order().ref == 51
    assert restore_order_ref_basis(2) == 52
    assert _order().ref == 52
    assert restore_order_ref_basis(100) == 101
    assert _order().ref == 101


@pytest.mark.parametrize(
    "value", [None, True, False, -1, 1.0, "1", object(), type("Int", (int,), {})(1)]
)
def test_bad_high_water_is_rejected_without_advancing_counter(fresh_refs, value):
    with pytest.raises(OrderRefError) as error:
        restore_order_ref_basis(value)
    assert error.value.code == "invalid_ref_high_water"
    assert _order().ref == 1


def test_shadowed_subclass_fails_before_advancing_counter(fresh_refs):
    class Shadow(BuyOrder):
        refbasis = itertools.count(1)

    try:
        with pytest.raises(OrderRefError) as error:
            restore_order_ref_basis(100)
        assert error.value.code == "ref_basis_shadowed"
        assert error.value.detail == "Shadow"
        assert _order().ref == 1
    finally:
        del Shadow.refbasis


@pytest.mark.parametrize("first", ["construction", "restore"])
def test_construction_and_restore_are_serialized_at_the_counter(fresh_refs, monkeypatch, first):
    entered, release = threading.Event(), threading.Event()
    results, errors = {}, []

    class BlockingCounter:
        def __init__(self):
            self.counter = itertools.count(1)
            self.first = True

        def __next__(self):
            if self.first:
                self.first = False
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release reference counter")
            return next(self.counter)

    monkeypatch.setattr(OrderBase, "refbasis", BlockingCounter())

    def construct():
        try:
            results["order"] = _order().ref
        except BaseException as error:
            errors.append(error)

    def restore():
        try:
            results["restore"] = restore_order_ref_basis(100)
        except BaseException as error:
            errors.append(error)

    first_call, second_call = (
        (construct, restore) if first == "construction" else (restore, construct)
    )
    first_thread = threading.Thread(target=first_call)
    second_thread = threading.Thread(target=second_call)
    first_thread.start()
    try:
        assert entered.wait(5)
        second_thread.start()
        second_thread.join(0.05)
        assert second_thread.is_alive()
    finally:
        release.set()
        first_thread.join(5)
        if second_thread.ident is not None:
            second_thread.join(5)
    assert not first_thread.is_alive() and not second_thread.is_alive()
    assert not errors
    assert results["restore"] == 101
    assert results["order"] == (1 if first == "construction" else 101)
    assert _order().ref >= 101


def test_concurrent_restores_and_orders_are_unique_and_respect_high_water(fresh_refs):
    count = 12
    start = threading.Barrier(count + 1)
    refs, errors = [], []

    def worker(index):
        try:
            start.wait(5)
            if index == 0:
                restore_order_ref_basis(1_000_000)
            else:
                refs.append(_order().ref)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    start.wait(5)
    for thread in threads:
        thread.join(5)
    assert all(not thread.is_alive() for thread in threads)
    assert not errors
    assert len(refs) == count - 1 and len(set(refs)) == len(refs)
    assert _order().ref > 1_000_000


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable on this platform")
def test_fork_child_recreates_a_held_process_lock():
    script = """
import os, signal
from backtrader import order
order._ORDER_REF_LOCK.acquire()
pid = os.fork()
if pid == 0:
    signal.alarm(3)
    try:
        assert order.BuyOrder(size=1, price=10, simulated=True).ref > 0
    except BaseException:
        os._exit(1)
    os._exit(0)
order._ORDER_REF_LOCK.release()
_, status = os.waitpid(pid, 0)
assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, timeout=10)
