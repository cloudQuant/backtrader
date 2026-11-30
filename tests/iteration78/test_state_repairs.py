import copy
import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from backtrader.brokers.btapi_state import PendingCommandStore, StrategyStateDir, WaitingOrderStore
from backtrader.brokers.btapi_state.legacy_export import export_legacy_execution_routing
from bt_api_runtime.strategy_state.atomic import LiveStateCorrupt, LiveStateError
from tests.unit.live_state._helpers import ACCOUNT_HASH, live_snapshot, place_record, waiting_order


@pytest.fixture
def state(tmp_path):
    return StrategyStateDir.initialize(str(tmp_path))


@pytest.mark.parametrize('field', ['net', 'price'])
@pytest.mark.parametrize('number', [float('nan'), float('inf'), float('-inf')])
def test_snapshot_rejects_nonfinite_on_write_and_read(state, field, number):
    valid = live_snapshot(state.strategy_uuid, position_prices={'rb2601': {'long': 10., 'short': 11.}})
    state.snapshot.write(valid)
    corrupt = copy.deepcopy(valid)
    if field == 'net':
        corrupt['positions']['rb2601']['net'] = number
    else:
        corrupt['position_prices']['rb2601']['long'] = number
    with pytest.raises(LiveStateError):
        state.snapshot.write(corrupt)
    corrupt.update(version=2, updated_at_utc='2026-11-05T01:00:00+00:00')
    Path(state.snapshot.path).write_text(yaml.safe_dump(corrupt), encoding='utf-8')
    with pytest.raises(LiveStateCorrupt):
        state.snapshot.read_for_live(ACCOUNT_HASH, 'CTP___FUTURE')


def test_snapshot_accepts_fractional_position_and_bounded_projection_fence(state):
    snap = live_snapshot(state.strategy_uuid, positions={'rb2601': {
        'long': {'total': 1.25, 'today': None, 'yesterday': None},
        'short': {'total': 0., 'today': None, 'yesterday': None}, 'net': 1.25}},
        position_prices={'rb2601': {'long': 3500., 'short': 0.}},
        projection_fences={'trade:1': {'kind':'direct_trade', 'symbol':'rb2601',
            'identity':{'trade_id':'abc'}, 'phase':'IN_PROGRESS'}})
    state.snapshot.write(snap)
    assert state.snapshot.read_for_live(ACCOUNT_HASH, 'CTP___FUTURE')['projection_fences'] == snap['projection_fences']
    snap['projection_fences']['trade:1']['identity']['amount'] = float('nan')
    with pytest.raises(LiveStateError):
        state.snapshot.write(snap)


def test_export_rejects_state_paths_and_aliases_before_writing(state, tmp_path):
    folder = Path(state.paths.state_dir)
    db, gateway = folder / 'execution_routing.sqlite', folder / 'gateway_execution_routing.sqlite'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE demo (status TEXT)')
        conn.execute("INSERT INTO demo VALUES ('COMPLETED')")
    gateway.write_bytes(b'gateway-state')
    alias = tmp_path / 'alias'
    alias.symlink_to(folder, target_is_directory=True)
    before = db.read_bytes(), gateway.read_bytes()
    for path in (db, gateway, alias / 'execution_routing.sqlite', alias / 'new.json'):
        with pytest.raises(LiveStateError):
            export_legacy_execution_routing(tmp_path, output_path=path)
        assert (db.read_bytes(), gateway.read_bytes()) == before
    out = tmp_path / 'export.json'
    result = export_legacy_execution_routing(tmp_path, output_path=out)
    assert result['readonly_verified'] and json.loads(out.read_text())['total_rows'] == 1
    with pytest.raises(LiveStateError):
        export_legacy_execution_routing(tmp_path, output_path=out)
    assert (db.read_bytes(), gateway.read_bytes()) == before


@pytest.mark.parametrize('field,value', [
    ('side','BUY'), ('size',0), ('size',float('nan')), ('size',float('inf')),
    ('exectype','INVALID'), ('price',float('nan')), ('local_seq',0),
    ('valid_intent',{'kind':'absolute','value':'invalid'}),
    ('target_session',{'trading_day':'bad','continuous_start_utc':'x','session_end_utc':'x'}),
    ('facts',[]), ('created_at_utc','bad'), ('updated_at_utc','bad'),
])
def test_waiting_corrupted_fields_never_reach_restore(state, field, value):
    wid = state.waiting.add(waiting_order())
    path = Path(state.waiting.path)
    saved = json.loads(path.read_text())
    saved['orders'][wid][field] = value
    path.write_text(json.dumps(saved), encoding='utf-8')
    with pytest.raises(LiveStateCorrupt):
        state.waiting.active()


def test_waiting_legacy_unbound_still_loads(state):
    wid = state.waiting.add(waiting_order())
    path = Path(state.waiting.path)
    saved = json.loads(path.read_text())
    saved['version'] = 1
    del saved['orders'][wid]['target_session']['calendar_ref']
    path.write_text(json.dumps(saved), encoding='utf-8')
    assert 'calendar_ref' not in state.waiting.active()[0]['target_session']


def test_waiting_unacknowledged_notice_survives_trim_and_restart(state):
    store = WaitingOrderStore(state.paths.strategy_dir, state.strategy_uuid, history_limit=2)
    ids = [store.add(waiting_order(local_seq=i, bt_ref=i)) for i in range(1, 6)]
    for wid in ids[:2]:
        assert store.transition(wid, 'WAITING', 'DISPATCHING')
        assert store.transition(wid, 'DISPATCHING', 'REJECTED', reason='restart_not_found_at_venue')
    for wid in ids[2:]:
        assert store.transition(wid, 'WAITING', 'CANCELLED')
    reloaded = WaitingOrderStore(state.paths.strategy_dir, state.strategy_uuid, history_limit=2)
    assert all(reloaded.get(wid)['status'] == 'REJECTED' for wid in ids[:2])
    assert reloaded.record_takeover(ids[0])
    assert reloaded.get(ids[0]) is None
    assert reloaded.get(ids[1])['status'] == 'REJECTED'


def test_pending_referenced_marker_and_notice_survive_history_trim(state):
    pending = PendingCommandStore(state.paths.strategy_dir, state.strategy_uuid, history_limit=1)
    wid = state.waiting.add(waiting_order())
    assert state.waiting.transition(wid, 'WAITING', 'DISPATCHING')
    marker = pending.commit(place_record(state.strategy_uuid), local_seq=1, bt_ref=11)
    assert pending.mark(marker, 'UNKNOWN')
    assert pending.resolve_order_query(marker, exchange_name='CTP___FUTURE', trading_day='20261105',
        status='TERMINAL', evidence='synthetic', final_status='not_found_at_venue')
    other = pending.commit(place_record(state.strategy_uuid, client_order_id='2'), local_seq=2, bt_ref=12)
    assert pending.mark(other, 'TERMINAL', final_status='filled')
    again = PendingCommandStore(state.paths.strategy_dir, state.strategy_uuid, history_limit=1)
    assert again.get(marker)['facts']['final_status'] == 'not_found_at_venue'
    assert state.waiting.get(wid)['status'] == 'DISPATCHING'


def test_default_history_limit_preserves_over_500_unacknowledged(state):
    from backtrader.brokers.btapi_state.waiting import normalize_waiting_order
    store = state.waiting
    raw = store._load()
    for i in range(1, 503):
        order = normalize_waiting_order(waiting_order(local_seq=i, bt_ref=i))
        order['status'] = 'REJECTED'
        order['facts'] = {'reason': 'restart_not_found_at_venue'}
        raw['history'].append(order)
    store._store(raw)
    assert len(WaitingOrderStore(state.paths.strategy_dir, state.strategy_uuid).history()) == 502


def test_projection_fence_rejects_oversized_and_too_deep(state):
    snap = live_snapshot(state.strategy_uuid)
    fence = {'kind': 'routed_delta', 'symbol': 'rb2601', 'phase': 'IN_PROGRESS',
             'identity': {'value': 'x' * 8193}}
    snap['projection_fences'] = {'fence': fence}
    with pytest.raises(LiveStateError):
        state.snapshot.write(snap)
    value = {'deep': 'value'}
    for _ in range(10):
        value = {'deep': value}
    fence['identity'] = value
    with pytest.raises(LiveStateError):
        state.snapshot.write(snap)


def test_pending_default_history_keeps_marker_referenced_by_waiting_order(state):
    from backtrader.brokers.btapi_state.pending import normalize_record
    wid = state.waiting.add(waiting_order())
    state.waiting.transition(wid, 'WAITING', 'DISPATCHING')
    pending = state.pending
    raw = pending._load()
    for i in range(1, 503):
        marker = normalize_record(place_record(state.strategy_uuid, client_order_id=str(i)),
                                  state.strategy_uuid, local_seq=i, bt_ref=i)
        marker['status'] = 'TERMINAL'
        marker['facts'] = {'final_status': 'filled'}
        raw['history'].append(marker)
    pinned_id = raw['history'][0]['marker_id']
    pending._store(raw)
    reloaded = PendingCommandStore(state.paths.strategy_dir, state.strategy_uuid)
    assert reloaded.get(pinned_id)['local_seq'] == 1
    assert len(reloaded.history()) == 501
