import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from backtrader.brokers.btapi_state import StrategyStateDir
from backtrader.observers import trade_logger as module
from backtrader.observers.trade_logger import TradeLogger
from tests.unit.live_state._helpers import live_snapshot


def logger_for(log_dir, startup=None):
    observer = object.__new__(TradeLogger)
    observer.p = SimpleNamespace(log_dir=str(log_dir), snapshot_file='current_position.yaml',
                                 startup_snapshot_file=startup, log_to_console=False)
    observer._get_datetime_str = lambda: '2026-11-30 10:00:00'
    observer._get_strategy_name = lambda: 'Strategy'
    observer._iter_position_datas = list
    observer._log_time_str = lambda: '2026-11-30 10:00:00'
    observer._report_positions = {}
    observer._report_portfolio = {'cash': None, 'value': None}
    return observer


def test_delayed_runtime_snapshot_after_negative_guard_is_preserved(tmp_path):
    state = StrategyStateDir.initialize(tmp_path)
    observer = logger_for(tmp_path / 'logs')
    path = Path(state.snapshot.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert observer._snapshot_owned_by_live_state(path) is False
    observer._save_position_snapshot()
    state.snapshot.write(live_snapshot(state.strategy_uuid), replace_foreign=True)
    before = path.read_bytes()
    observer._save_position_snapshot()
    observer._save_position_snapshot()
    assert path.read_bytes() == before
    assert state.snapshot.read()['strategy_uuid'] == state.strategy_uuid


def test_runtime_replace_between_validation_and_write_preserves_new_inode(tmp_path, monkeypatch):
    state = StrategyStateDir.initialize(tmp_path)
    observer = logger_for(tmp_path / 'logs')
    path = Path(state.snapshot.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    observer._save_position_snapshot()
    replacement = tmp_path / 'replacement.yaml'
    replacement.write_text(yaml.safe_dump(dict(live_snapshot(state.strategy_uuid), version=2,
        updated_at_utc='2026-11-30T01:00:00+00:00')), encoding='utf-8')
    expected = replacement.read_bytes()
    original = module.yaml.safe_load
    def read_then_replace(stream):
        parsed = original(stream)
        os.replace(replacement, path)
        return parsed
    monkeypatch.setattr(module.yaml, 'safe_load', read_then_replace)
    observer._save_position_snapshot()
    assert path.read_bytes() == expected


@pytest.mark.parametrize('contents', ['not valid: [', 'any: other', '', 'version: 3\nmode: live\n'])
def test_unrecognized_or_corrupt_files_are_never_overwritten(tmp_path, contents):
    observer = logger_for(tmp_path)
    path = tmp_path / 'current_position.yaml'
    path.write_text(contents, encoding='utf-8')
    assert observer._snapshot_owned_by_live_state(path)
    observer._save_position_snapshot()
    assert path.read_text(encoding='utf-8') == contents


def test_permission_error_denies_write(tmp_path, monkeypatch):
    path = tmp_path / 'current_position.yaml'
    path.write_text('sensitive local state', encoding='utf-8')
    observer = logger_for(tmp_path)
    real_open = module.os.open
    def denied(target, flags, *args, **kwargs):
        if os.fspath(target) == str(path):
            raise PermissionError('synthetic')
        return real_open(target, flags, *args, **kwargs)
    monkeypatch.setattr(module.os, 'open', denied)
    observer._save_position_snapshot()
    assert path.read_text(encoding='utf-8') == 'sensitive local state'


def test_startup_snapshot_cannot_overwrite_live_snapshot(tmp_path):
    state = StrategyStateDir.initialize(tmp_path)
    state.snapshot.write(live_snapshot(state.strategy_uuid))
    observer = logger_for(tmp_path / 'logs', startup='current_position.yaml')
    path = Path(state.snapshot.path)
    before = path.read_bytes()
    observer._save_startup_position_snapshot()
    assert path.read_bytes() == before


def test_logger_can_refresh_own_snapshot_multiple_times(tmp_path):
    observer = logger_for(tmp_path)
    observer._save_position_snapshot()
    observer._get_datetime_str = lambda: '2026-11-30 10:05:00'
    observer._save_position_snapshot()
    parsed = yaml.safe_load((tmp_path / 'current_position.yaml').read_text(encoding='utf-8'))
    assert parsed['datetime'] == '2026-11-30 10:05:00'


def test_symlink_to_legacy_file_is_not_followed(tmp_path):
    path = tmp_path / 'current_position.yaml'
    target = tmp_path / 'target.yaml'
    target.write_text('datetime: old\nstrategy: S\npositions: {}\n', encoding='utf-8')
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip('symlinks unavailable')
    before = target.read_bytes()
    logger_for(tmp_path)._save_position_snapshot()
    assert target.read_bytes() == before
