"""Iteration 77: focused concurrency/fault-injection evidence on fake APIs.

These tests exercise only Backtrader coordination. They do not contact a
provider, start a service, or prove remote exactly-once effects.
"""

from dataclasses import dataclass
import threading

import pytest

from backtrader.stores.btapistore.store_event_batch import (
    StoreEventBatchCoordinator,
    StoreEventBatchError,
)


@dataclass
class _Batch:
    sequence: int
    events: tuple
    exchange_name: str = "TEST"
    event_epoch: str = "epoch-1"
    batch_id: str = "batch-1"
    blocked_error_code: str | None = None

    @property
    def batch_sequence(self):
        return self.sequence


class _Api:
    def __init__(self, *batches):
        self.token = object()
        self.batches = list(batches)
        self.acks = []
        self.ack_error = None

    def register_event_consumer(self, venue):
        return self.token

    def poll_event_batch(self, venue, token, **kwargs):
        return self.batches.pop(0)

    def ack_event_batch(self, venue, token, batch):
        self.acks.append(batch.sequence)
        if self.ack_error is not None:
            raise self.ack_error
        return False


def _coordinator(*batches):
    return StoreEventBatchCoordinator(_Api(*batches), "TEST")


def test_concurrent_drain_is_mutually_exclusive_without_advancing_the_loser():
    entered = threading.Event()
    release = threading.Event()
    api = _Api(_Batch(1, ({"sequence": 1},)))
    coordinator = StoreEventBatchCoordinator(api, "TEST")
    coordinator.claim()
    seen = []

    def dispatch(_venue, event):
        seen.append(event["sequence"])
        entered.set()
        assert release.wait(5)

    first = threading.Thread(target=lambda: coordinator.drain_once(dispatch))
    first.start()
    assert entered.wait(5)
    with pytest.raises(StoreEventBatchError) as blocked:
        coordinator.drain_once(lambda *_args: seen.append(99))
    assert blocked.value.code == "store_event_batch_busy"
    assert coordinator.next_event_index == 0
    release.set()
    first.join(5)
    assert not first.is_alive()
    assert seen == [1]
    assert coordinator.next_event_index == 0
    assert coordinator.state == "claimed"


def test_sequence_regression_is_refused_before_dispatch_or_ack():
    api = _Api(_Batch(1, ({"sequence": 1},)), _Batch(1, ({"sequence": 2},)))
    coordinator = StoreEventBatchCoordinator(api, "TEST")
    coordinator.claim()
    seen = []
    coordinator.drain_once(lambda _venue, event: seen.append(event["sequence"]))
    with pytest.raises(StoreEventBatchError) as blocked:
        coordinator.drain_once(lambda _venue, event: seen.append(event["sequence"]))
    assert blocked.value.code == "event_batch_binding_invalid"
    assert blocked.value.phase == "batch_binding"
    assert seen == [1]
    assert api.acks == [1]
    assert coordinator.state == "batch_binding_blocked"
    assert coordinator.outstanding_batch is not None


def test_dispatch_failure_retains_the_uncertain_event_without_retry_or_ack():
    api = _Api(_Batch(1, ({"sequence": 1}, {"sequence": 2})))
    coordinator = StoreEventBatchCoordinator(api, "TEST")
    coordinator.claim()
    seen = []

    def fail_second(_venue, event):
        seen.append(event["sequence"])
        if event["sequence"] == 2:
            raise RuntimeError("injected projection failure")

    with pytest.raises(StoreEventBatchError) as blocked:
        coordinator.drain_once(fail_second)
    assert blocked.value.phase == "dispatch_unknown"
    assert coordinator.state == "dispatch_unknown"
    assert coordinator.next_event_index == 1
    assert seen == [1, 2]
    assert api.acks == []
    with pytest.raises(StoreEventBatchError):
        coordinator.drain_once(fail_second)
    assert seen == [1, 2]


def test_ack_failure_preserves_the_retained_lease_and_forbids_replay():
    api = _Api(_Batch(1, ({"sequence": 1},)))
    api.ack_error = RuntimeError("injected uncertain ACK")
    coordinator = StoreEventBatchCoordinator(api, "TEST")
    coordinator.claim()
    seen = []
    with pytest.raises(StoreEventBatchError) as blocked:
        coordinator.drain_once(lambda _venue, event: seen.append(event["sequence"]))
    assert blocked.value.phase == "ack_unknown"
    assert coordinator.state == "ack_unknown"
    assert coordinator.outstanding_batch is not None
    assert seen == [1]
    assert api.acks == [1]
    with pytest.raises(StoreEventBatchError):
        coordinator.drain_once(lambda _venue, event: seen.append(event["sequence"]))
    assert seen == [1]
    assert api.acks == [1]
