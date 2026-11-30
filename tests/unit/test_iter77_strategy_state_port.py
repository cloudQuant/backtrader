"""Ordinary BackBroker no longer owns durable strategy state."""

import pytest

from backtrader.brokers.bbroker import BackBroker


def test_old_strategy_dir_parameter_is_rejected_without_creating_state(tmp_path):
    with pytest.raises(TypeError, match="strategy_dir"):
        BackBroker(strategy_dir=str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_backbroker_has_no_persistent_sequence_or_strategy_state_port():
    broker = BackBroker()
    assert not hasattr(broker, "_local_sequence")
    assert not hasattr(broker, "set_strategy_state_port")
    broker.start()
    broker.stop()
    assert not hasattr(broker, "_local_sequence")
