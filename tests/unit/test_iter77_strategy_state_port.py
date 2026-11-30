"""Backtest-local state shares the durable sequence without live imports."""

import json
import subprocess
import sys

import pytest

_RUN = '\nimport json, sys\nfrom backtrader.brokers.bbroker import BackBroker\nfrom backtrader.order import OrderBase\n\nbroker = BackBroker(strategy_dir=sys.argv[1])\nbroker.start()\nallocator = broker._local_sequence\nallocated = allocator.allocate(10000 if sys.argv[2] == "first" else None)\nprint(json.dumps({"seq": allocated, "ref": next(OrderBase.refbasis),\n                  "uuid": allocator.strategy_uuid,\n                  "live": sorted(name for name in sys.modules\n                                 if name.startswith(("backtrader.brokers.btapi_state", "bt_api_")))}))\nbroker.stop()\n'


def _run(directory, stage):
    result = subprocess.run(
        [sys.executable, "-c", _RUN, str(directory), stage],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_first_run_restart_and_ref_high_water_without_live_imports(tmp_path):
    first = _run(tmp_path, "first")
    second = _run(tmp_path, "restart")
    assert (first["seq"], second["seq"]) == (1, 2)
    assert first["uuid"] == second["uuid"]
    assert second["ref"] > 10000
    assert first["live"] == second["live"] == []


def test_missing_identity_with_pending_state_is_not_reinitialized(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    pending = state / "pending.json"
    pending.write_text('{"version": 1, "active": {"unknown": {}}}')
    before = pending.read_bytes()
    result = subprocess.run(
        [sys.executable, "-c", _RUN, str(tmp_path), "first"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "state_dir_not_empty" in result.stderr
    assert pending.read_bytes() == before
    assert not (state / "identity.json").exists()


def test_instance_port_is_closed_on_stop():
    from backtrader.brokers.bbroker import BackBroker

    class Port:
        def __init__(self):
            self.seen = []
            self.closed = False

        def sequence_for(self, strategy_dir):
            self.seen.append(strategy_dir)
            return None

        def close(self):
            self.closed = True

    broker = BackBroker()
    port = Port()
    broker.set_strategy_state_port(port)
    broker.start()
    with pytest.raises(RuntimeError, match="already active"):
        broker.set_strategy_state_port(Port())
    broker.stop()
    assert port.seen == [None]
    assert port.closed


def test_failed_start_closes_port_and_preserves_state_error():
    from backtrader.brokers.bbroker import BackBroker

    class Port:
        closed = False

        def sequence_for(self, strategy_dir):
            raise ValueError("original state error")

        def close(self):
            self.closed = True
            raise RuntimeError("close failed")

    broker = BackBroker()
    port = Port()
    broker.set_strategy_state_port(port)
    with pytest.raises(ValueError, match="original state error"):
        broker.start()
    assert port.closed
