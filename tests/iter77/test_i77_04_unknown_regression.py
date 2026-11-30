"""I77-04 UNKNOWN send regression, using only temporary state and fakes."""

import pytest

pytest.importorskip("bt_api_py", reason="direct mode needs the bt_api_py SDK DTOs")

from tests.iter77.tools.i77_04_capture_direct_golden import (  # noqa: E402
    SCENARIOS,
    capture_unknown_send_recovery_and_stop,
)
from tests.unit.brokers.direct._fakes import Env, SYMBOL  # noqa: E402


def test_unknown_send_is_persisted_and_never_resent(tmp_path):
    env = Env(tmp_path)
    try:
        result = capture_unknown_send_recovery_and_stop(env)
    finally:
        env.close()

    sent = result["sent"]
    assert sent["queued_outcomes"] == 0  # the injected UNKNOWN was consumed
    assert sent["durable_before_send"] is True
    assert sent["place_calls"] == 1 and sent["cancel_calls"] == 0
    assert sent["order_status"] == "Submitted" and sent["outcome_unknown"] is True
    assert sent["marker_status"] == "DISPATCHED" and sent["send_outcome"] == "unknown"
    assert sent["blocked"] == {SYMBOL: "pending_unknown"}

    blocked = result["blocked"]
    assert blocked["second_status"] == "Rejected"
    assert blocked["second_error"] == "pending_unknown" and blocked["place_calls"] == 1

    stopped = result["stopped"]
    assert stopped["summary"]["status"] == "STOPPED_WITH_WORKING_ORDERS"
    assert stopped["summary"]["unresolved_working_orders"] == 1
    assert stopped["marker_status"] == "DISPATCHED" and stopped["send_outcome"] == "unknown"
    assert stopped["place_calls"] == 1 and stopped["cancel_calls"] == 1

    recovered = result["recovered"]
    assert recovered["marker_status"] == "DISPATCHED" and recovered["send_outcome"] == "unknown"
    assert recovered["unknown_markers"] == [recovered["marker_id"]]
    assert recovered["blocked"] == {SYMBOL: "pending_unverified"}
    assert recovered["third_error"] == "pending_unverified"
    assert recovered["place_calls_after_retry"] == 1

    final = result["final"]
    assert final["marker_status"] == "DISPATCHED" and final["send_outcome"] == "unknown"
    assert final["blocked"] == {SYMBOL: "pending_unverified"}
    assert final["place_calls"] == 1 and final["cancel_calls"] == 1
    assert final["summary"]["mode"] == "direct"
    # A durable unresolved dispatch must prevent claiming a clean stop, even
    # when the incomplete recovery query did not recreate a working order.
    assert final["summary"]["status"] != "STOPPED"


def test_historical_unknown_golden_did_not_inject_unknown_or_stop(tmp_path):
    env = Env(tmp_path)
    try:
        broker, _ = SCENARIOS["unknown_send_and_stop"](env)
        assert len(env.api.place_calls) == 1
        assert list(env.api.outcomes) == [{"sent": False, "error_code": None}]
        assert broker.direct_writes_blocked() == {}
        assert broker.get_shutdown_summary()["status"] == "NOT_STARTED"
    finally:
        env.close()
