"""Iteration 77 · I77-04: frozen snapshot goldens for Direct/Gateway modes.

The goldens under ``tests/iter77/goldens/{direct,gateway}/`` were captured with
the frozen fake facade (``tests/unit/brokers/direct/_fakes.py`` and the real
``create_gateway_store`` composition root) before the G3 entry-point split.
G3b behavior diffing re-runs the same scenario code and compares against these
frozen snapshots: any unapproved difference (order status/notification sequence,
positions, error codes, shutdown summaries, state files) fails here.

Evidence level: UNIT/FAKE. No provider, network or account is involved.
The historical ``unknown_send_and_stop`` replay did not inject UNKNOWN before
dispatch or call stop; it only preserves that old snapshot for comparison.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

_GOLDENS = Path(__file__).resolve().parent / "goldens"
REPO = Path(__file__).resolve().parents[2]

# Fields that are legitimately non-deterministic across captures; they are
# asserted for shape, not for value.
_VOLATILE = {"strategy_uuid", "updated_at_utc"}


def _normalize(node):
    """Blank the legitimately volatile leaf values (recursively)."""
    if isinstance(node, dict):
        return {
            k: ("<uuid>" if k in _VOLATILE and isinstance(v, str) and v else _normalize(v))
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_normalize(item) for item in node]
    return node


_DIRECT = pytest.importorskip("bt_api_py", reason="direct mode needs the bt_api_py SDK DTOs")


def _load(kind: str, name: str) -> dict:
    return json.loads((_GOLDENS / kind / f"i77_04_{kind}_golden.json").read_text(encoding="utf-8"))[
        name
    ]


def _capture_direct(scenario_name: str):
    """Re-run a direct scenario in a fresh interpreter (isolated global ref
    counter) through the same capture code, returning the JSON snapshot."""
    import subprocess
    import sys as _sys

    code = (
        "import json,sys;"
        f"sys.path.insert(0, {str(REPO)!r});"
        "from tests.iter77.tools import i77_04_capture_direct_golden as cap;"
        "import tempfile;"
        "from pathlib import Path;"
        "from tests.unit.brokers.direct._fakes import Env;"
        f"scenario = cap.SCENARIOS[{scenario_name!r}];"
        "tmp = Path(tempfile.mkdtemp(prefix='i77_04_sub_'));"
        "env = Env(tmp);"
        "broker, orders = scenario(env);"
        "snap = cap.capture(env, broker, orders);"
        "from backtrader.brokers.btapibroker.base_btapi_broker import BaseBtApiBroker;"
        "raw = BaseBtApiBroker.get_shutdown_summary(broker);"
        "env.close();"
        "print(json.dumps({'snapshot': snap, 'raw_summary': raw}, sort_keys=True))"
    )
    result = subprocess.run(
        [_sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"scenario subprocess failed: {result.stderr[-2000:]}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def _capture_gateway(scenario_name: str):
    from tests.iter77.tools import i77_04_capture_gateway_golden as cap

    import tempfile

    from backtrader.stores import ProcessModeFence

    tmp = Path(tempfile.mkdtemp(prefix=f"i77_04_gw_replay_{scenario_name}_"))
    ProcessModeFence._reset_for_tests()
    result = cap.SCENARIOS[scenario_name](tmp)
    ProcessModeFence._reset_for_tests()
    return result


# ---------------------------------------------------------------------------
# Direct mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "scenario",
    [
        "open_partial_reject_duplicate",
        "cancel",
        "unknown_send_and_stop",
        "stop_and_summary",
        "reconnect_recovery",
    ],
)
def test_direct_golden_matches_current_behavior(scenario: str) -> None:
    golden = _normalize(_load("direct", scenario))
    captured = _normalize(_capture_direct(scenario))
    current = captured["snapshot"]
    # Check the original raw summary against the frozen bytes before checking
    # the actual Direct subclass projection, including all other fields.
    assert captured["raw_summary"] == golden["shutdown_summary"]
    assert current["shutdown_summary"] == {**captured["raw_summary"], "mode": "direct"}
    current["shutdown_summary"] = captured["raw_summary"]
    assert current == golden, (
        f"Direct scenario {scenario!r} diverged from the frozen golden; "
        "an unapproved behavior change must not pass silently"
    )


# ---------------------------------------------------------------------------
# Gateway mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "scenario",
    [
        "healthy_gate",
        "gateway_unavailable",
        "risk_unavailable",
        "monitor_stop_new",
        "shutdown_summary",
    ],
)
def test_gateway_golden_matches_current_behavior(scenario: str) -> None:
    _ = pytest.importorskip("bt_api_base", reason="gateway mode needs the SDK DTOs")
    golden = _normalize(_load("gateway", scenario))
    current = _normalize(_capture_gateway(scenario))
    assert current == golden, (
        f"Gateway scenario {scenario!r} diverged from the frozen golden; "
        "an unapproved behavior change must not pass silently"
    )
