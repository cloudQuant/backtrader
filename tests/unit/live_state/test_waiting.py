import json

import pytest

from backtrader.brokers.btapi_state import LiveStateError, WaitingOrderStore

from ._helpers import waiting_order


def test_add_get_and_fifo_order(state):
    store = state.waiting
    late = store.add(waiting_order(local_seq=5))
    early = store.add(waiting_order(local_seq=2, offset="open"))
    assert [o["waiting_id"] for o in store.waiting()] == [early, late]
    stored = store.get(late)
    assert stored["status"] == "WAITING"
    assert stored["offset"] == "close_today"  # never rewritten
    assert stored["valid_intent"] == {"kind": "day", "value": None}
    with open(store.path, encoding="utf-8") as handle:
        assert set(json.load(handle)["orders"]) == {early, late}


def test_transition_is_compare_and_set(state):
    store = state.waiting
    waiting_id = store.add(waiting_order())
    assert store.transition(waiting_id, "WAITING", "DISPATCHING", attempt=1)
    assert store.transition(waiting_id, "WAITING", "DISPATCHING") is False
    assert store.get(waiting_id)["status"] == "DISPATCHING"
    assert store.transition(waiting_id, "DISPATCHING", "WAITING", reason="not_sent")
    assert store.transition(waiting_id, "WAITING", "DISPATCHING")
    assert store.transition(waiting_id, "DISPATCHING", "DISPATCHED", marker_id="m-1")
    assert store.active() == []
    final = store.get(waiting_id)
    assert final["status"] == "DISPATCHED"
    assert final["facts"] == {"attempt": 1, "reason": "not_sent", "marker_id": "m-1"}
    assert store.transition(waiting_id, "DISPATCHING", "DISPATCHED") is False
    assert store.transition("missing", "WAITING", "CANCELLED") is False


def test_competing_stores_only_one_wins(state):
    waiting_id = state.waiting.add(waiting_order())
    other = WaitingOrderStore(state.strategy_dir, state.strategy_uuid)
    assert state.waiting.transition(waiting_id, "WAITING", "DISPATCHING")
    assert other.transition(waiting_id, "WAITING", "CANCELLED") is False
    assert other.get(waiting_id)["status"] == "DISPATCHING"


@pytest.mark.parametrize(
    "pair",
    [
        ("WAITING", "DISPATCHED"),
        ("WAITING", "WAITING"),
        ("DISPATCHING", "CANCELLED"),
        ("DISPATCHED", "WAITING"),
        ("CANCELLED", "WAITING"),
        ("WAITING", "BOGUS"),
    ],
)
def test_illegal_pairs_raise(state, pair):
    waiting_id = state.waiting.add(waiting_order())
    with pytest.raises(LiveStateError) as info:
        state.waiting.transition(waiting_id, *pair)
    assert info.value.code == "waiting_transition_illegal"
    assert state.waiting.get(waiting_id)["status"] == "WAITING"


@pytest.mark.parametrize(
    "overrides",
    [
        {"side": "long"},
        {"size": 0},
        {"size": True},
        {"exectype": "Historical"},
        {"price": None},
        {"exectype": "StopLimit", "pricelimit": None},
        {"offset": "close_yday"},
        {"position_side": "LONG"},
        {"valid_intent": {"kind": "day", "value": "2026-11-06"}},
        {"valid_intent": {"kind": "absolute", "value": "2026-11-06T15:00:00"}},
        {"valid_intent": {"kind": "timedelta", "value": -5}},
        {"target_session": {"trading_day": "20261106"}},
        {
            "target_session": {
                "trading_day": "20261106",
                "continuous_start_utc": "2026-11-05T15:00:00+00:00",
                "session_end_utc": "2026-11-05T13:00:00+00:00",
            }
        },
        {"status": "DISPATCHING"},
        {"local_seq": 0},
        {"unexpected": 1},
        {"extra": {"api_key": "x"}},
    ],
)
def test_add_rejects_invalid_orders(state, overrides):
    with pytest.raises(LiveStateError) as info:
        state.waiting.add(waiting_order(**overrides))
    assert info.value.code in ("waiting_invalid", "secret_field_rejected")
    assert state.waiting.active() == []


def test_absolute_and_timedelta_validity_intents(state):
    absolute = waiting_order(valid_intent={"kind": "absolute", "value": "2026-11-06T07:00:00Z"})
    assert state.waiting.add(absolute)
    delta = waiting_order(local_seq=2, valid_intent={"kind": "timedelta", "value": 3600})
    assert state.waiting.add(delta)


def test_duplicate_local_seq_and_waiting_id_rejected(state):
    waiting_id = state.waiting.add(waiting_order())
    with pytest.raises(LiveStateError) as info:
        state.waiting.add(waiting_order())
    assert info.value.code == "waiting_duplicate"
    with pytest.raises(LiveStateError) as info:
        state.waiting.add(waiting_order(local_seq=9, waiting_id=waiting_id))
    assert info.value.code == "waiting_duplicate"
    assert state.waiting.transition(waiting_id, "WAITING", "CANCELLED")
    with pytest.raises(LiveStateError):
        state.waiting.add(waiting_order(local_seq=9, waiting_id=waiting_id))


def test_history_is_bounded(state):
    store = WaitingOrderStore(state.strategy_dir, state.strategy_uuid, history_limit=2)
    ids = []
    for seq in range(1, 5):
        waiting_id = store.add(waiting_order(local_seq=seq))
        assert store.transition(waiting_id, "WAITING", "EXPIRED")
        ids.append(waiting_id)
    assert [o["waiting_id"] for o in store.history()] == ids[-2:]


def test_takeover_of_a_restart_rejected_notice_is_recorded_once(state):
    """D63-38 a: a waiting order rejected at restart is re-notified until taken over."""
    store = state.waiting
    rejected = store.add(waiting_order(local_seq=1))
    assert store.transition(rejected, "WAITING", "DISPATCHING")
    assert store.transition(
        rejected, "DISPATCHING", "REJECTED", reason="restart_not_found_at_venue", marker_id="m"
    )
    cancelled = store.add(waiting_order(local_seq=2))
    assert store.transition(cancelled, "WAITING", "CANCELLED", reason="strategy_cancel")
    waiting = store.add(waiting_order(local_seq=3))
    dispatched = store.add(waiting_order(local_seq=4))
    assert store.transition(
        dispatched, "WAITING", "DISPATCHING", reason="restart_not_found_at_venue"
    )
    assert store.transition(dispatched, "DISPATCHING", "DISPATCHED", marker_id="m4")
    assert store.record_takeover(dispatched) is False  # only a REJECTED order has a notice
    assert store.record_takeover(cancelled) is False  # nothing to take over
    assert store.record_takeover(waiting) is False  # not terminal
    assert store.record_takeover("missing") is False
    assert store.record_takeover(rejected) is True
    first = store.get(rejected)["facts"]["taken_over_at_utc"]
    assert first and store.get(rejected)["facts"]["reason"] == "restart_not_found_at_venue"
    assert store.record_takeover(rejected) is True
    assert store.get(rejected)["facts"]["taken_over_at_utc"] == first
    assert store.get(rejected)["status"] == "REJECTED"


CALENDAR_REF = "ctp:calendar:2026.11.05.1"
LEGACY_TARGET_SESSION = {
    "trading_day": "20261106",
    "continuous_start_utc": "2026-11-05T13:00:00+00:00",
    "session_end_utc": "2026-11-05T15:00:00+00:00",
}


def _read_state(store):
    with open(store.path, encoding="utf-8") as handle:
        return json.load(handle)


def _write_state(store, payload):
    with open(store.path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def _make_legacy_record(store, **overrides):
    """Add a record, then rewrite it as a version-1 record without a calendar ref."""
    waiting_id = store.add(waiting_order(**overrides))
    raw = _read_state(store)
    raw["orders"][waiting_id]["target_session"].pop("calendar_ref")
    raw["version"] = 1
    _write_state(store, raw)
    return waiting_id


def test_new_order_binds_the_calendar_reference(state):
    waiting_id = state.waiting.add(waiting_order())
    record = state.waiting.get(waiting_id)
    assert record["target_session"]["calendar_ref"] == CALENDAR_REF
    # The original identity and target day stay unchanged.
    assert record["bt_ref"] == 11
    assert record["target_session"]["trading_day"] == "20261106"


def test_new_order_without_a_calendar_reference_is_refused(state):
    with pytest.raises(LiveStateError) as info:
        state.waiting.add(waiting_order(target_session=LEGACY_TARGET_SESSION))
    assert info.value.code == "waiting_invalid"
    assert state.waiting.active() == []
    empty = dict(LEGACY_TARGET_SESSION, calendar_ref="")
    with pytest.raises(LiveStateError) as info:
        state.waiting.add(waiting_order(target_session=empty))
    assert info.value.code == "waiting_invalid"


def test_legacy_version_one_record_is_readable_but_stays_unbound(state):
    waiting_id = _make_legacy_record(state.waiting)
    (record,) = state.waiting.active()
    assert record["waiting_id"] == waiting_id
    assert record["target_session"] == LEGACY_TARGET_SESSION
    assert "calendar_ref" not in record["target_session"]
    assert record["status"] == "WAITING"  # loading never rewrites a record


def test_legacy_record_gets_a_recorded_disposition_without_status_change(state):
    waiting_id = _make_legacy_record(state.waiting)
    assert state.waiting.record_calendar_disposition(waiting_id, "legacy_unbound") is True
    first = state.waiting.get(waiting_id)
    assert first["status"] == "WAITING"
    assert first["facts"]["calendar_disposition"] == "legacy_unbound"
    stamp = first["facts"]["calendar_disposition_at_utc"]
    assert stamp
    # Idempotent: the first timestamp is kept and no transition is appended.
    assert state.waiting.record_calendar_disposition(waiting_id, "legacy_unbound") is True
    second = state.waiting.get(waiting_id)
    assert second["facts"]["calendar_disposition_at_utc"] == stamp
    assert second["transitions"] == []


def test_record_calendar_disposition_rejects_unknown_reasons(state):
    waiting_id = state.waiting.add(waiting_order())
    with pytest.raises(LiveStateError) as info:
        state.waiting.record_calendar_disposition(waiting_id, "made_up")
    assert info.value.code == "calendar_disposition_invalid"
    assert "calendar_disposition" not in state.waiting.get(waiting_id)["facts"]


def test_invalid_calendar_reference_is_corrupt_and_fails_closed(state):
    waiting_id = state.waiting.add(waiting_order())
    raw = _read_state(state.waiting)
    raw["orders"][waiting_id]["target_session"]["calendar_ref"] = 5
    _write_state(state.waiting, raw)
    with pytest.raises(LiveStateError):
        state.waiting.active()
    with pytest.raises(LiveStateError):
        state.waiting.add(waiting_order(local_seq=2))


def test_version_one_is_upgraded_on_the_next_durable_write(state):
    legacy_id = _make_legacy_record(state.waiting)
    new_id = state.waiting.add(waiting_order(local_seq=2))
    raw = _read_state(state.waiting)
    assert raw["version"] == 2
    # Other people's records are preserved, never guessed at or dropped.
    assert raw["orders"][legacy_id]["target_session"] == LEGACY_TARGET_SESSION
    assert raw["orders"][new_id]["target_session"]["calendar_ref"] == CALENDAR_REF


def test_takeover_record_never_raises(state, monkeypatch):
    from backtrader.brokers.btapi_state import waiting as waiting_module

    store = state.waiting
    rejected = store.add(waiting_order())
    assert store.transition(rejected, "WAITING", "REJECTED", reason="restart_not_found_at_venue")

    def broken(path, obj):
        raise OSError("disk full")

    monkeypatch.setattr(waiting_module, "atomic_write_json", broken)
    assert store.record_takeover(rejected) is False
    monkeypatch.undo()
    assert "taken_over_at_utc" not in store.get(rejected)["facts"]
