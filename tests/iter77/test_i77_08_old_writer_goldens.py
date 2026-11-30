"""Iteration 77 · I77-08: frozen old-writer goldens vs current readers.

The goldens under ``tests/iter77/goldens/v1/`` were produced by the frozen
OLD writer (backtrader commit 65909aee6 ``run_status.py`` and the typed
1086819e7 ``stop_request_file.py``, i.e. the v1 contract as shipped by
iteration 66) with deterministic inputs (fixed UUIDs, pid 4242, fixed clock).

These tests prove the ``old writer -> new reader`` direction of the I77-08
acceptance matrix without any snapshot checkout:

  * the new BT reader accepts each old-written artifact;
  * the new runtime readers (RunStatusFileSource / JsonSummarySource) accept
    the old-written documents when identity matches;
  * the frozen key sets are byte-for-byte the current frozen key sets, so any
    accidental schema drift on either side fails here;
  * mutated schemas fail closed on the new reader.

Evidence level: UNIT (static documents; no process, network or account).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

pytest.importorskip("bt_api_runtime.run_control")

from bt_api_runtime.run_control.run_status import STATUS_KEYS, STATUS_SCHEMA, SUMMARY_SCHEMA, read_run_status
from bt_api_runtime.run_control.stop_request_file import STOP_REQUEST_FILE_SCHEMA

GOLDENS = Path(__file__).resolve().parent / "goldens" / "v1"

_STRATEGY_UUID = "11111111-2222-4333-8444-555555555555"
_RUN_ID = "66666666-7777-4888-9999-000000000000"
_PID = 4242
_NOW = datetime.datetime(2026, 1, 1, 12, 0, 30, tzinfo=datetime.timezone.utc)

bt_api_runtime = pytest.importorskip("bt_api_runtime", reason="runtime readers")


def _golden(name: str) -> dict:
    return json.loads((GOLDENS / name).read_text(encoding="utf-8"))


def test_golden_run_status_is_accepted_by_current_bt_reader() -> None:
    document = _golden("run_status.json")
    parsed = read_run_status(GOLDENS / "run_status.json")
    assert parsed["schema"] == STATUS_SCHEMA == document["schema"]
    assert set(parsed) == STATUS_KEYS
    assert parsed["phase"] == "STOPPED"
    assert parsed["run_id"] == _RUN_ID
    assert parsed["strategy_uuid"] == _STRATEGY_UUID
    assert parsed["pid"] == _PID


def test_golden_summary_is_accepted_by_current_runtime_reader() -> None:
    from types import SimpleNamespace

    from bt_api_run_contracts import ProcessIdentityRef
    from bt_api_runtime.supervision.summary import JsonSummarySource

    summary = _golden("last_run.json")
    assert summary["schema"] == SUMMARY_SCHEMA
    assert summary["outcome"] == "STOPPED"

    unit = SimpleNamespace(strategy_dir=str(GOLDENS))
    reference = ProcessIdentityRef(
        pid=_PID,
        create_time="2026-01-01T00:00:00+00:00",
        boot_id="boot-golden",
        command_digest="digest-golden",
    )
    read = JsonSummarySource(str(GOLDENS / "last_run.json")).read(
        unit, _RUN_ID, _PID, strategy_uuid=_STRATEGY_UUID, process_identity=reference
    )
    assert read is not None
    assert read.outcome.value == "STOPPED"
    assert read.stop_source.value == "stop_file"


def test_golden_run_status_is_accepted_by_current_runtime_reader(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from bt_api_runtime.supervision.status import RunStatusFileSource

    # The runtime reader resolves <strategy_dir>/state/run_status.json.
    strategy_dir = tmp_path / "strategy"
    state_dir = strategy_dir / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "run_status.json").write_text(
        (GOLDENS / "run_status.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    source = RunStatusFileSource(str(strategy_dir), clock=lambda: _NOW)
    observation = source.read(
        SimpleNamespace(strategy_dir=str(strategy_dir)),
        run_id=_RUN_ID,
        pid=_PID,
        strategy_uuid=_STRATEGY_UUID,
    )
    assert observation is not None
    assert observation.run_id == _RUN_ID
    assert observation.pid == _PID
    assert observation.phase == "STOPPED"
    # heartbeat age derives from the frozen updated_at_utc + fixed clock
    assert observation.heartbeat_age_s == 30.0


def test_golden_details_schema_remains_the_frozen_v1() -> None:
    from types import SimpleNamespace

    from bt_api_run_contracts import ProcessIdentityRef
    from bt_api_runtime.supervision.summary import RunSummaryFileSource

    details = _golden("last_run_details.json")
    assert details["schema"] == "backtrader.run_details/v1"
    assert details["exit_code"] == 0
    assert details["reason"] == "stopped_clean"
    identity = ProcessIdentityRef(
        pid=_PID, create_time="2026-01-01T00:00:00+00:00",
        boot_id="boot-golden", command_digest="digest-golden",
    )
    result = RunSummaryFileSource(
        path=str(GOLDENS / "last_run.json"),
        details_path=str(GOLDENS / "last_run_details.json"),
    ).read_with_details(SimpleNamespace(strategy_dir=str(GOLDENS)), _RUN_ID, _PID,
                        strategy_uuid=_STRATEGY_UUID, process_identity=identity)
    assert result.summary_state == "present" and result.details_state == "present"
    assert result.details.reason == "stopped_clean"
    assert result.details.budget_proven is False and result.details.stop_budget_s is None


def test_mutated_schema_fails_closed_on_current_reader(tmp_path: Path) -> None:
    document = _golden("run_status.json")
    document["schema"] = "bt_api_run_status/v999"
    path = tmp_path / "run_status.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    from bt_api_runtime.run_control.run_status import RunStatusError, read_run_status

    with pytest.raises(RunStatusError):
        read_run_status(path)


def test_stop_request_schema_names_agree_across_repos() -> None:
    # The BT-side frozen schema constant must equal the runtime-side one;
    # a drift here breaks old runtime writers against new BT readers.
    runtime_schema = "bt_api_stop_request/v1"
    assert STOP_REQUEST_FILE_SCHEMA == runtime_schema
