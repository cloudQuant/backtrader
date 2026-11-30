"""RunStatusWriter owns its own per-strategy lock; no provider or account."""

import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

import pytest

pytest.importorskip("bt_api_runtime.run_control")

from bt_api_runtime.run_control import RunStatusError, RunStatusWriter
from bt_api_runtime.run_control import run_status


def writer(path, **kwargs):
    return RunStatusWriter(
        path,
        run_id=str(uuid.uuid4()),
        strategy_uuid=str(uuid.uuid4()),
        heartbeat_interval_s=0.05,
        **kwargs,
    )


def test_lock_spans_stopped_heartbeat_and_finish_is_idempotent(tmp_path):
    first, second = writer(tmp_path), writer(tmp_path)
    first.start()
    first.stop_heartbeat()
    before = Path(first.path).read_bytes()
    with pytest.raises(RunStatusError, match="writer_already_active"):
        second.start()
    with pytest.raises(RunStatusError, match="writer_already_active"):
        second.finish(broker_summary={"status": "STOPPED"})
    assert Path(first.path).read_bytes() == before
    assert not Path(first.last_run_path).exists()
    conclusion = first.finish(broker_summary={"status": "STOPPED"})
    second.start()
    try:
        before = Path(first.path).read_bytes()
        assert first.finish() is conclusion
        assert Path(first.path).read_bytes() == before
        with pytest.raises(RunStatusError, match="writer_closed"):
            first.start()
    finally:
        second.finish(broker_summary={"status": "STOPPED"})


def test_finish_without_start_locks_and_releases(tmp_path):
    first, second = writer(tmp_path), writer(tmp_path)
    assert first.finish(broker_summary={"status": "STOPPED"}).summary_written
    second.start()
    second.finish(broker_summary={"status": "STOPPED"})


def test_other_process_is_refused_until_owner_finished(tmp_path):
    first = writer(tmp_path)
    first.start()
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH", ""))))
    code = "import sys, uuid\nfrom bt_api_runtime.run_control import RunStatusWriter, RunStatusError\nw=RunStatusWriter(sys.argv[1],strategy_uuid=str(uuid.uuid4()))\ntry: w.start()\nexcept RunStatusError as exc: print(exc.code)\nelse:\n print('acquired')\n w.finish(broker_summary={'status':'STOPPED'})\n"

    def child():
        return subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=True,
        ).stdout.strip()

    try:
        assert child() == "writer_already_active"
    finally:
        first.finish(broker_summary={"status": "STOPPED"})
    assert child() == "acquired"


def test_concurrent_start_and_finish_same_instance(tmp_path):
    instance = writer(tmp_path)
    barrier = threading.Barrier(3)
    errors = []
    results = []

    def start():
        barrier.wait()
        try:
            instance.start()
        except RunStatusError as exc:
            errors.append(exc.code)

    def finish():
        barrier.wait()
        results.append(instance.finish(broker_summary={"status": "STOPPED"}))

    threads = [threading.Thread(target=start), threading.Thread(target=finish)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    assert errors in ([], ["writer_closed"])
    assert len(results) == 1 and results[0].summary_written
    other = writer(tmp_path)
    other.start()
    other.finish(broker_summary={"status": "STOPPED"})


def test_concurrent_finish_only_writes_once(tmp_path, monkeypatch):
    instance = writer(tmp_path)
    original = run_status.atomic_write_json
    calls = []

    def record(path, document):
        calls.append(os.path.basename(path))
        return original(path, document)

    monkeypatch.setattr(run_status, "atomic_write_json", record)
    barrier = threading.Barrier(3)
    results = []

    def finish():
        barrier.wait()
        results.append(instance.finish(broker_summary={"status": "STOPPED"}))

    threads = [threading.Thread(target=finish) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    assert len(results) == 2 and results[0] is results[1]
    assert calls.count("last_run.json") == calls.count("last_run_details.json") == 1


def test_live_heartbeat_cannot_release_lock_after_join_timeout(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = 0

    def facts():
        nonlocal calls
        calls += 1
        if calls > 1:
            entered.set()
            assert release.wait(10)
        return None

    first, second = writer(tmp_path, facts_provider=facts), writer(tmp_path)
    first.start()
    try:
        assert entered.wait(5)
        stop = first.stop_heartbeat
        monkeypatch.setattr(first, "stop_heartbeat", lambda timeout=5.0: stop(timeout=0.01))
        with pytest.raises(RunStatusError, match="heartbeat_still_running"):
            first.finish(broker_summary={"status": "STOPPED"})
        with pytest.raises(RunStatusError, match="writer_already_active"):
            second.start()
    finally:
        release.set()
        first._thread.join(5)
    assert first.finish(broker_summary={"status": "STOPPED"}).summary_written
    second.start()
    second.finish(broker_summary={"status": "STOPPED"})


def test_exit_after_timeout_releases_only_when_heartbeat_exits(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = 0

    def facts():
        nonlocal calls
        calls += 1
        if calls > 1:
            entered.set()
            assert release.wait(10)
        return None

    first, second = writer(tmp_path, facts_provider=facts), writer(tmp_path)
    first.start()
    assert entered.wait(5)
    stop = first.stop_heartbeat
    monkeypatch.setattr(first, "stop_heartbeat", lambda timeout=5.0: stop(timeout=0.01))
    try:
        first.__exit__(None, None, None)
        with pytest.raises(RunStatusError, match="writer_already_active"):
            second.start()
    finally:
        release.set()
        first._thread.join(5)
    import time

    deadline = time.monotonic() + 5
    while True:
        try:
            second.start()
            break
        except RunStatusError as exc:
            assert exc.code == "writer_already_active" and time.monotonic() < deadline
            time.sleep(0.01)
    second.finish(broker_summary={"status": "STOPPED"})


def test_summary_write_failure_releases_owner(tmp_path, monkeypatch):
    first = writer(tmp_path)
    original = run_status.atomic_write_json

    def fail_summary(path, document):
        if os.path.basename(path) == "last_run.json":
            raise OSError("test failure")
        return original(path, document)

    monkeypatch.setattr(run_status, "atomic_write_json", fail_summary)
    result = first.finish(broker_summary={"status": "STOPPED"})
    assert not result.summary_written and result.exit_code == 1
    second = writer(tmp_path)
    second.start()
    second.stop_heartbeat()
    second.__exit__(None, None, None)


def test_lock_directory_failure_does_not_write_and_returns_failed_conclusion(tmp_path, monkeypatch):
    instance = writer(tmp_path)

    def fail(_path):
        raise OSError("test failure")

    monkeypatch.setattr(run_status, "_ensure_state_dir", fail)
    result = instance.finish(broker_summary={"status": "STOPPED"})
    assert not result.summary_written and result.exit_code == 1
    assert not (tmp_path / "state").exists()


def test_conclusion_construction_failure_returns_failure_and_releases(tmp_path, monkeypatch):
    instance = writer(tmp_path)

    def fail(*args, **kwargs):
        raise ValueError("test invalid conclusion")

    monkeypatch.setattr(run_status, "derive_outcome", fail)
    result = instance.finish(broker_summary={"status": "STOPPED"})
    assert result.outcome == "UNKNOWN" and result.exit_code == 1
    assert result.summary_written is False and result.details["summary_written"] is False
    assert instance.finish() is result
    other = writer(tmp_path)
    other.start()
    other.__exit__(None, None, None)


def test_initial_status_write_failure_retains_lock_until_exit(tmp_path, monkeypatch):
    first, second = writer(tmp_path), writer(tmp_path)
    original = run_status.atomic_write_json

    def fail_status(path, document):
        if os.path.basename(path) == "run_status.json":
            raise OSError("test failure")
        return original(path, document)

    monkeypatch.setattr(run_status, "atomic_write_json", fail_status)
    first.start()
    try:
        with pytest.raises(RunStatusError, match="writer_already_active"):
            second.start()
    finally:
        first.__exit__(None, None, None)
    second.start()
    second.__exit__(None, None, None)


def test_writer_lock_is_independent_of_live_run_lock(tmp_path):
    from backtrader.brokers.btapi_state import StrategyStateDir

    state = StrategyStateDir.initialize(tmp_path)
    with state.acquire_run_lock():
        instance = writer(tmp_path)
        instance.start()
        assert (tmp_path / "state" / "run_status_writer.lock").exists()
        assert instance.finish(broker_summary={"status": "STOPPED"}).summary_written


def test_thread_start_failure_releases_writer_lock(tmp_path, monkeypatch):
    first, second = writer(tmp_path), writer(tmp_path)

    def fail_start(_thread):
        raise RuntimeError("cannot start")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="cannot start"):
            first.start()
    second.start()
    second.__exit__(None, None, None)


def test_reentrant_lifecycle_from_facts_cannot_release_or_write(tmp_path):
    observed = []
    instance = None

    def facts():
        for operation in (
            instance.start,
            instance.finish,
            lambda: instance.__exit__(None, None, None),
        ):
            try:
                operation()
            except RunStatusError as exc:
                observed.append(exc.code)
        return None

    instance = writer(tmp_path, facts_provider=facts)
    instance.start()
    instance.stop_heartbeat()
    assert observed and set(observed) == {"writer_busy"}
    other = writer(tmp_path)
    with pytest.raises(RunStatusError, match="writer_already_active"):
        other.start()
    assert instance.finish(broker_summary={"status": "STOPPED"}).summary_written
    other.start()
    other.__exit__(None, None, None)
