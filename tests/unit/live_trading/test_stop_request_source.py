"""Stop request source and first request time (iteration 66, §5.2 B1 remainder).

Iteration 62's :class:`~backtrader.live_trading.TerminateStop` turns SIGTERM into
``cerebro.runstop()``.  The process contract additionally needs *which* source
requested the stop and *when* it was first requested (the supervisor's
``t_term`` and the status/summary files).  A non-signal entry point reuses the
same latch, so a stop-file request and a signal have identical effects.

Evidence: UNIT/FAKE.
"""

from __future__ import annotations

import signal
import sys
import time

import pytest

pytest.importorskip("bt_api_runtime.run_control")

from bt_api_runtime.run_control import stop_on_terminate


class _FakeCerebro:
    def __init__(self, active=True):
        self._run_active = active
        self.stops = 0

    def request_stop(self):
        self.stops += 1
        return True

    def create_stop_request(self):
        return self.request_stop


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


def test_request_state_is_empty_before_any_request():
    termination = stop_on_terminate(_FakeCerebro())
    assert termination.request_state() is None
    assert termination.source is None and termination.requested_at_utc is None


def test_a_non_signal_request_stops_an_active_run_and_records_its_source():
    cerebro = _FakeCerebro()
    with stop_on_terminate(cerebro) as termination:
        termination.request("stop_file")
        _wait_for(lambda: cerebro.stops == 1)
        assert cerebro.stops == 1
        source, at = termination.request_state()
        assert source == "stop_file"
        assert at.endswith("+00:00")


def test_only_the_first_request_is_recorded():
    cerebro = _FakeCerebro()
    with stop_on_terminate(cerebro) as termination:
        termination.request("stop_file", signal=False)
        _wait_for(lambda: cerebro.stops == 1)
        first = termination.request_state()
        termination.request("internal")
        _wait_for(lambda: cerebro.stops == 2)
        assert termination.request_state() == first
        assert cerebro.stops == 2  # the later request still repeats the request


def test_a_request_before_the_run_opens_is_latched():
    cerebro = _FakeCerebro(active=False)
    with stop_on_terminate(cerebro) as termination:
        termination.request("stop_file")
        _wait_for(lambda: cerebro.stops == 1)
        assert cerebro.stops == 1
        assert termination.request_state()[0] == "stop_file"


def test_an_unknown_source_collapses_to_a_finite_code():
    with stop_on_terminate(_FakeCerebro()) as termination:
        termination.request("0 123456 password")
        _wait_for(lambda: termination.source is not None)
        assert termination.request_state()[0] == "internal"


def test_a_signal_records_its_name_and_time():
    if sys.platform == "win32" or not hasattr(signal, "SIGTERM"):  # pragma: no cover - platform
        pytest.skip("SIGTERM is not delivered to a Python handler here")
    cerebro = _FakeCerebro()
    with stop_on_terminate(cerebro) as termination:
        signal.raise_signal(signal.SIGTERM)
        _wait_for(lambda: termination.count == 1)
        assert termination.count == 1 and termination.received == "SIGTERM"
        source, at = termination.request_state()
        assert source == "SIGTERM" and at.endswith("+00:00")


def test_the_status_writer_reads_the_request_through_the_provider(tmp_path):
    from bt_api_runtime.run_control import RunStatusWriter, read_run_status
    import uuid

    directory = tmp_path / "strategy"
    directory.mkdir()
    cerebro = _FakeCerebro(active=False)
    termination = stop_on_terminate(cerebro)
    writer = RunStatusWriter(
        directory,
        run_id=str(uuid.uuid4()),
        strategy_uuid=str(uuid.uuid4()),
        heartbeat_interval_s=0.05,
        stop_request_provider=termination.request_state,
    )
    writer.start()
    try:
        with termination:
            termination.request("stop_file")
            _wait_for(lambda: termination.source is not None)
            writer._write_status()
            document = read_run_status(writer.path)
            assert document["stop_source"] == "stop_file"
            assert document["stop_requested_at_utc"] == termination.requested_at_utc
    finally:
        writer.stop_heartbeat()
