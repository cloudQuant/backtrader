"""UNIT file interop: current candidate writers and readers, no account access.

Earlier old-source cross-validation is historical evidence; this test does
not require retired source imports or claim mixed-version compatibility.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("bt_api_runtime.run_control")

import bt_api_runtime.run_control.run_status as current_rs
import bt_api_runtime.run_control.stop_request_file as current_stop

pytest.importorskip("bt_api_runtime")
import bt_api_run_contracts as contracts
from bt_api_runtime.supervision import status as current_status
from bt_api_runtime.supervision import summary as current_summary
from bt_api_runtime.supervision import stop_file as current_channel

SID = "11111111-2222-4333-8444-555555555555"
RUN = "66666666-7777-4888-9999-000000000000"
COMMAND = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
NOW = dt.datetime(2026, 1, 1, 12, tzinfo=dt.timezone.utc)
IDENTITY = {"pid": os.getpid(), "create_time": "2026-01-01T00:00:00+00:00",
            "boot_id": "boot-golden", "command_digest": "digest-golden", "source": "provided"}
SUMMARY_KEYS = {"schema", "strategy_uuid", "run_id", "process", "outcome", "stop_source",
                "stop_requested_at_utc", "working_orders_unresolved", "write_in_flight_unresolved",
                "unknown_unresolved", "startup_rejected", "rejection_code"}
DETAIL_KEYS = {"schema", "strategy_uuid", "run_id", "pid", "process_identity_source", "outcome",
               "exit_code", "reason", "broker_status", "broker_summary", "stop_source",
               "stop_requested_at_utc", "heartbeat_sequence", "heartbeat_interval_s", "stop_budget",
               "write_block_reasons", "unknown_unresolved_count", "active_order_count", "last_error_code",
               "exception_type"}
STOP_KEYS = {"schema", "strategy_uuid", "run_id", "command_id", "nonce", "requested_at_utc", "expires_at_utc"}


@pytest.fixture
def versions():
    return current_rs, current_status, current_summary, current_channel, current_stop


def _write(writer_module, directory):
    writer = writer_module.RunStatusWriter(str(directory), run_id=RUN, strategy_uuid=SID,
                                           process_identity=IDENTITY, clock=lambda: NOW)
    writer.note_stop_request("stop_file", NOW.isoformat())
    result = writer.finish(broker_summary={"status": "STOPPED", "orders": 0})
    assert result.summary_written
    return directory / "state"


def _read_summary(module, directory):
    identity = contracts.ProcessIdentityRef(**{k: IDENTITY[k] for k in ("pid", "create_time", "boot_id", "command_digest")})
    return module.RunSummaryFileSource(str(directory)).read_with_details(
        SimpleNamespace(strategy_dir=str(directory)), RUN, os.getpid(), strategy_uuid=SID,
        process_identity=identity)


def test_bt_writer_to_runtime_readers(tmp_path, versions):
    writer, status, summary, _, _ = versions
    state = _write(writer, tmp_path)
    names = ("run_status.json", "last_run.json", "last_run_details.json")
    docs = {name: json.loads((state / name).read_text()) for name in names}
    assert set(docs["run_status.json"]) == current_rs.STATUS_KEYS
    assert set(docs["last_run.json"]) == SUMMARY_KEYS
    assert set(docs["last_run_details.json"]) == DETAIL_KEYS
    observation = status.RunStatusFileSource(str(tmp_path), clock=lambda: NOW).read(
        SimpleNamespace(strategy_dir=str(tmp_path)), run_id=RUN, pid=os.getpid(), strategy_uuid=SID)
    assert observation is not None and observation.phase == "STOPPED"
    assert observation.run_id == RUN and observation.pid == os.getpid()
    assert observation.budget_proven is False and observation.stop_budget_s is None
    result = _read_summary(summary, tmp_path)
    assert result.summary_state == "present" and result.summary.outcome.value == "STOPPED"
    assert result.details_state == "present" and result.details.reason == "stopped_clean"
    assert result.details.run_id == RUN and result.details.pid == os.getpid()
    assert result.details.budget_proven is False and result.details.stop_budget_s is None


class Clock:
    def utc_now(self):
        return NOW.isoformat()


def test_runtime_writer_to_bt_reader(tmp_path, versions):
    _, _, _, channel, reader = versions
    source = channel.StopFileChannel(str(tmp_path), clock=Clock())
    published = source.publish("unit", strategy_uuid=SID, run_id=RUN, command_id=COMMAND)
    assert published.delivered
    path = Path(published.path)
    original = json.loads(path.read_text())
    assert set(original) == STOP_KEYS
    poller = reader.StopRequestFileSource(path, strategy_uuid=SID, run_id=RUN, clock=lambda: NOW)
    first = poller.poll()
    assert first == ("stop_file", NOW.isoformat())
    assert poller.poll() == first
    original["nonce"] = str(uuid.uuid4())
    path.write_text(json.dumps(original))
    assert poller.poll() is None


@pytest.mark.parametrize("mutation", ["schema", "identity", "missing", "extra", "type"])
def test_summary_mutations_are_not_accepted(tmp_path, versions, mutation):
    writer, _, summary, _, _ = versions
    state = _write(writer, tmp_path)
    path = state / "last_run.json"
    doc = json.loads(path.read_text())
    if mutation == "schema": doc["schema"] = "bt_api_run_summary/v999"
    elif mutation == "identity": doc["run_id"] = str(uuid.uuid4())
    elif mutation == "missing": del doc["outcome"]
    elif mutation == "extra": doc["extra"] = True
    else: doc["startup_rejected"] = "false"
    path.write_text(json.dumps(doc))
    result = _read_summary(summary, tmp_path)
    assert result.summary is None and result.details is None
    assert result.details_state == "no_summary"


def test_details_requires_summary_and_valid_identity(tmp_path, versions):
    writer, _, summary, _, _ = versions
    state = _write(writer, tmp_path)
    path = state / "last_run_details.json"
    original = json.loads(path.read_text())
    original["run_id"] = str(uuid.uuid4())
    path.write_text(json.dumps(original))
    result = _read_summary(summary, tmp_path)
    assert result.summary is not None and result.details is None
    assert result.details_state == "identity_mismatch"
    original["schema"] = "backtrader.run_details/v999"
    path.write_text(json.dumps(original))
    assert _read_summary(summary, tmp_path).details_state == "schema_unknown"
    (state / "last_run.json").unlink()
    result = _read_summary(summary, tmp_path)
    assert result.summary is None and result.details is None and result.details_state == "no_summary"


@pytest.mark.parametrize("mutation", ["schema", "identity", "expired", "future", "ttl", "missing", "extra", "type"])
def test_stop_request_mutations_fail_closed(tmp_path, versions, mutation):
    _, _, _, channel, reader = versions
    published = channel.StopFileChannel(str(tmp_path), clock=Clock()).publish(
        "unit", strategy_uuid=SID, run_id=RUN, command_id=COMMAND)
    path = Path(published.path)
    doc = json.loads(path.read_text())
    if mutation == "schema": doc["schema"] = "bt_api_stop_request/v999"
    elif mutation == "identity": doc["run_id"] = str(uuid.uuid4())
    elif mutation == "expired":
        doc["requested_at_utc"] = (NOW - dt.timedelta(seconds=2)).isoformat()
        doc["expires_at_utc"] = (NOW - dt.timedelta(seconds=1)).isoformat()
    elif mutation == "future":
        doc["requested_at_utc"] = (NOW + dt.timedelta(seconds=61)).isoformat()
        doc["expires_at_utc"] = (NOW + dt.timedelta(seconds=300)).isoformat()
    elif mutation == "ttl": doc["expires_at_utc"] = (NOW + dt.timedelta(seconds=86401)).isoformat()
    elif mutation == "missing": del doc["nonce"]
    elif mutation == "extra": doc["extra"] = True
    else: doc["nonce"] = 12
    path.write_text(json.dumps(doc))
    assert reader.StopRequestFileSource(path, strategy_uuid=SID, run_id=RUN, clock=lambda: NOW).poll() is None


@pytest.mark.parametrize("mutation", ["schema", "identity", "missing", "type"])
def test_status_mutations_fail_closed(tmp_path, versions, mutation):
    writer, status, _, _, _ = versions
    path = _write(writer, tmp_path) / "run_status.json"
    doc = json.loads(path.read_text())
    if mutation == "schema": doc["schema"] = "bt_api_run_status/v999"
    elif mutation == "identity": doc["run_id"] = str(uuid.uuid4())
    elif mutation == "missing": del doc["phase"]
    else: doc["pid"] = "42"
    path.write_text(json.dumps(doc))
    result = status.RunStatusFileSource(str(tmp_path), clock=lambda: NOW).read(
        SimpleNamespace(strategy_dir=str(tmp_path)), run_id=RUN, pid=os.getpid(), strategy_uuid=SID)
    assert result is None


def test_unproven_numeric_budget_is_not_exposed(tmp_path, versions):
    writer, status, summary, _, _ = versions
    state = _write(writer, tmp_path)
    path = state / "run_status.json"
    document = json.loads(path.read_text())
    document["budget_proven"] = False
    document["stop_budget_s"] = 123.0
    path.write_text(json.dumps(document))
    observation = status.RunStatusFileSource(str(tmp_path), clock=lambda: NOW).read(
        SimpleNamespace(strategy_dir=str(tmp_path)), run_id=RUN, pid=os.getpid(), strategy_uuid=SID)
    assert observation is not None and observation.budget_proven is False
    assert observation.stop_budget_s is None
    path = state / "last_run_details.json"
    document = json.loads(path.read_text())
    document["stop_budget"]["proven"] = False
    document["stop_budget"]["total_seconds"] = 123.0
    path.write_text(json.dumps(document))
    result = _read_summary(summary, tmp_path)
    assert result.details is not None and result.details.budget_proven is False
    assert result.details.stop_budget_s is None


def test_failed_summary_write_withdraws_existing_summary(tmp_path, versions):
    writer, _, summary, _, _ = versions
    path = _write(writer, tmp_path) / "last_run_details.json"
    document = json.loads(path.read_text())
    document["summary_written"] = False
    path.write_text(json.dumps(document))
    result = _read_summary(summary, tmp_path)
    assert result.summary is None and result.summary_state == "summary_write_failed"
    assert result.details is not None and result.details.summary_written is False


def test_details_whitelist_and_invalid_count(tmp_path, versions):
    writer, _, summary, _, _ = versions
    path = _write(writer, tmp_path) / "last_run_details.json"
    document = json.loads(path.read_text())
    document["extra"] = "not exposed"
    del document["active_order_count"]
    path.write_text(json.dumps(document))
    result = _read_summary(summary, tmp_path)
    assert result.details_state == "present" and result.details.active_order_count is None
    assert not hasattr(result.details, "extra")
    document["active_order_count"] = "0"
    path.write_text(json.dumps(document))
    result = _read_summary(summary, tmp_path)
    assert result.summary is not None and result.details is None and result.details_state == "invalid"
