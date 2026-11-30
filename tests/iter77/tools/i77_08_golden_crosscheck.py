"""I77-08 old-writer→new-reader golden cross-validation (iter 77).

Loads the frozen OLD writer source (commit 65909aee6 for run_status and
1086819e7-typed stop_request_file) as an isolated module inside the current
package, writes the four v1 artifacts with it, then reads each artifact with
the CURRENT readers:

  * Runtime run_control readers for run status and stop requests
  * runtime-side: bt_api_runtime.supervision.status.RunStatusFileSource,
    bt_api_runtime.supervision.summary.JsonSummarySource,
    bt_api_runtime.supervision.stop_file.StopFileChannel (as new writer) /
    BT StopRequestFileSource (as old reader) for the reverse direction.

Run:  python tests/iter77/tools/i77_08_golden_crosscheck.py [old_run_status.py old_stop_request.py]
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import uuid as uuidmod
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

OLD_RUN_STATUS = sys.argv[1] if len(sys.argv) > 1 else "/tmp/old_run_status.py"
OLD_STOP_REQUEST = sys.argv[2] if len(sys.argv) > 2 else "/tmp/old_stop_request.py"

import backtrader  # noqa: E402
import bt_api_runtime.run_control.run_status as new_rs  # noqa: E402
import bt_api_runtime.run_control.stop_request_file as new_srf  # noqa: E402


def _load_old_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Isolate the historical source's old relative imports inside this test tool;
# the frozen source itself and the installed Backtrader API are not modified.
from backtrader.brokers import btapi_state as _state

_historical_package = types.ModuleType("backtrader._i77_history")
_historical_package.__path__ = []
sys.modules[_historical_package.__name__] = _historical_package
_prior_live_state = sys.modules.get("backtrader.live_state")
sys.modules["backtrader.live_state"] = _state
try:
    old_rs = _load_old_module("backtrader._i77_history.old_run_status", OLD_RUN_STATUS)
    old_srf = _load_old_module("backtrader._i77_history.old_stop_request", OLD_STOP_REQUEST)
finally:
    if _prior_live_state is None:
        sys.modules.pop("backtrader.live_state", None)
    else:
        sys.modules["backtrader.live_state"] = _prior_live_state

# runtime readers
try:
    RUNTIME_SRC = Path(
        os.environ.get(
            "I77_RUNTIME_SRC",
            "/Users/yunjinqi/Documents/new_projects/bt_api_runtime/runtime/src",
        )
    )
    sys.path.insert(0, str(RUNTIME_SRC))
    from bt_api_runtime.supervision.status import RunStatusFileSource
    from bt_api_runtime.supervision.summary import JsonSummarySource
    from bt_api_runtime.supervision.stop_file import StopFileChannel
    HAVE_RUNTIME = True
except Exception:
    HAVE_RUNTIME = False

RESULTS: list = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="i77_08_"))

    # ------------------------------------------------------------------
    # 1) run_status.json / last_run.json / last_run_details.json:
    #    OLD RunStatusWriter -> current Runtime readers
    # ------------------------------------------------------------------
    sid = str(uuidmod.uuid4())
    run_id = str(uuidmod.uuid4())
    w = old_rs.RunStatusWriter(
        str(tmp), run_id=run_id, heartbeat_interval_s=0.05,
        strategy_uuid=sid,
        process_identity={"pid": os.getpid(), "create_time": "2026-11-29T00:00:00+00:00",
                          "boot_id": "boot-1", "command_digest": "digest-1",
                          "source": "provided"},
    )
    w.start()
    time.sleep(0.1)
    w.note_stop_request("stop_file", "2026-11-29T00:00:00+00:00")
    w.finish(broker_summary={"status": "STOPPED", "orders": 0})
    w.stop_heartbeat()

    state = tmp / "state"
    artifacts = sorted(p.name for p in state.iterdir())
    check(
        "old writer produced the three artifacts",
        {"run_status.json", "last_run.json", "last_run_details.json"}
        <= set(artifacts),
        ", ".join(artifacts),
    )

    # Current Runtime run_control reader: the parser functions themselves
    doc = json.loads((state / "run_status.json").read_text())
    parsed = new_rs.read_run_status(state / "run_status.json")
    check(
        "Runtime run_control reader accepts the old-written run_status",
        parsed is not None and parsed["phase"] == "STOPPED",
        f"phase={parsed['phase'] if parsed else None}",
    )

    summary = json.loads((state / "last_run.json").read_text())
    check(
        "last_run written by old writer has the frozen v1 schema",
        summary["schema"] == old_rs.SUMMARY_SCHEMA == new_rs.SUMMARY_SCHEMA,
        summary["schema"],
    )
    old_summary_keys = set(json.loads((state / "last_run.json").read_text()).keys())
    check(
        "old-written summary key set equals the new writer's frozen 12 fields",
        old_summary_keys == {
            "schema", "strategy_uuid", "run_id", "process", "outcome", "stop_source",
            "stop_requested_at_utc", "working_orders_unresolved", "write_in_flight_unresolved",
            "unknown_unresolved", "startup_rejected", "rejection_code",
        },
        f"{len(old_summary_keys)} fields",
    )

    if HAVE_RUNTIME:
        from bt_api_run_contracts import ProcessIdentityRef

        unit = SimpleNamespace(strategy_dir=str(tmp))
        obs = RunStatusFileSource(str(tmp)).read(
            unit, run_id=run_id, pid=os.getpid(), strategy_uuid=sid
        )
        check(
            "new runtime RunStatusFileSource reads old-written run_status",
            obs is not None and getattr(obs, "phase", None) == "STOPPED",
            f"phase={getattr(obs, 'phase', None)}",
        )
        sm = JsonSummarySource(str(state / "last_run.json")).read(
            unit,
            run_id,
            os.getpid(),
            strategy_uuid=sid,
            process_identity=ProcessIdentityRef(
                pid=os.getpid(),
                create_time="2026-11-29T00:00:00+00:00",
                boot_id="boot-1",
                command_digest="digest-1",
            ),
        )
        check(
            "new runtime JsonSummarySource reads old-written last_run",
            sm is not None and sm.outcome.value == "STOPPED",
            f"outcome={getattr(sm, 'outcome', None)}",
        )
    else:
        check("runtime readers available", False, "bt_api_runtime not importable")

    # ------------------------------------------------------------------
    # 2) stop-request: NEW runtime StopFileChannel -> OLD BT reader
    # ------------------------------------------------------------------
    if HAVE_RUNTIME:
        from bt_api_run_contracts import ProcessIdentityRef  # noqa: F401

        control = tmp / "control"

        class _Clock:
            def utc_now(self) -> str:
                return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())

            def monotonic(self) -> float:
                return 0.0

            def sleep(self, seconds: float) -> None:
                return None

        channel = StopFileChannel(
            str(control),
            clock=_Clock(),
            guard=None,
        )
        result = channel.publish(
            "i77_unit",
            strategy_uuid=sid,
            run_id=run_id,
            command_id=str(uuidmod.uuid4()),
        )
        check(
            "new runtime writer delivered a stop request",
            bool(getattr(result, "delivered", False)),
            f"code={getattr(result, 'code', None)}",
        )
        # OLD BT reader reads the file written by the NEW runtime writer
        old_reader = old_srf.StopRequestFileSource(
            getattr(result, "path", str(control)), strategy_uuid=sid, run_id=run_id
        )
        first = old_reader.poll()
        check(
            "OLD BT StopRequestFileSource reads the new-written stop request",
            first is not None and first[0] == "stop_file",
            f"first={first}",
        )
        # idempotence of the old reader
        again = old_reader.poll()
        check(
            "old reader duplicate read returns the same state (idempotent)",
            again == first,
            f"again={again}",
        )

    # ------------------------------------------------------------------
    # 3) mutation negative cases: an unknown schema must fail-closed on the
    #    new reader
    # ------------------------------------------------------------------
    mutated = json.loads((state / "run_status.json").read_text())
    mutated["schema"] = "bt_api_run_status/v999"
    try:
        new_rs._validate_status_document(mutated)
        check("new reader rejects unknown schema (fail-closed)", False, "accepted")
    except new_rs.RunStatusError:
        check("new reader rejects unknown schema (fail-closed)", True)
    except Exception as exc:
        check("new reader rejects unknown schema (fail-closed)", False, type(exc).__name__)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
