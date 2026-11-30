"""I77-04 snapshot-golden capture for the Gateway mode (iteration 77).

Mirrors ``i77_04_capture_direct_golden.py`` for the Gateway Broker built
through the real composition root (``create_gateway_store`` + the 007_ctp
config, as in ``tests/unit/brokers/gateway/test_five_component_fault_matrix.py``).

Records per scenario: the readiness gate decision (allowed action or the
finite refusal code), the broker shutdown summary, and the final state files.
Output: tests/iter77/goldens/gateway/i77_04_gateway_golden.json.

Run:  python tests/iter77/tools/i77_04_capture_gateway_golden.py [out.json]
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

import pytest  # noqa: E402
import yaml  # noqa: E402
from tests.unit._ctp_public_templates import committed_template  # noqa: E402

pytest.importorskip("bt_api_base", reason="gateway mode needs the SDK DTOs")

from bt_api_base.gateway_direct_protocol import GatewayCommandBinding  # noqa: E402

from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost  # noqa: E402
from backtrader.brokers.btapi_state.state_dir import StrategyStateDir  # noqa: E402
from backtrader.stores import (  # noqa: E402
    GatewayReadinessProof,
    LiveCompositionError,
    ProcessModeFence,
    create_gateway_store,
)

SAMPLE_GATEWAY_YAML = REPO / "examples/live/007_ctp_gateway/sa_dual_ma_gateway/config.yaml"


def _setup_gateway(tmp_path: Path):
    state = StrategyStateDir.initialize(tmp_path, mode="gateway")
    raw = yaml.safe_load(committed_template(SAMPLE_GATEWAY_YAML))
    text = yaml.safe_dump(raw, sort_keys=False).replace(
        "replace-with-registered-strategy-uuid", state.strategy_uuid
    )
    cfg = yaml.safe_load(text)
    cfg["mode"] = "gateway"
    gw_b = cfg["gateway_strategy"]["binding"]
    binding = GatewayCommandBinding(
        journal_id=gw_b["journal_id"],
        account_scope=gw_b["account_scope"],
        strategy_scope=gw_b["strategy_scope"],
        principal=gw_b["principal"],
    )
    host = GatewayPendingHost.upgrade_for_gateway(
        state.strategy_dir, state.strategy_uuid, binding
    )
    profiles = {
        "security": {"role": "client", "secret_key": "SUPER_SECRET_CURVE_KEY_DO_NOT_LEAK"},
        "risk-security": {"role": "client", "secret_key": "RISK_SECRET_KEY_DO_NOT_LEAK"},
        "execution-security": {"role": "client", "secret_key": "EXEC_SECRET_KEY_DO_NOT_LEAK"},
    }
    now_ns = time.time_ns()
    proof = GatewayReadinessProof(
        schema_version=1,
        proof_generation=1,
        issued_at_ns=now_ns - 1_000_000,
        expires_at_ns=now_ns + 60_000_000_000,
        gateway_service_id="gateway",
        gateway_instance_id="instance",
        gateway_scope_ref="scope",
        account_scope=binding.account_scope,
        strategy_scope=binding.strategy_scope,
        route="CTP___FUTURE",
        strategy_principal_has_submit=False,
        strategy_principal_has_reserve=False,
        delegated_cancel_enabled=True,
        risk_required=True,
        risk_service_ref="risk-a",
        risk_protocol_version="v1",
        risk_state="READY",
        execution_required=True,
        execution_service_ref="execution-a",
        execution_protocol_version="v2",
        execution_state="READY",
        execution_direct_path_disabled=True,
        monitor_required=True,
        monitor_service_ref="monitor-a",
        monitor_protocol_version="v1",
        last_acked_heartbeat_age_ms=100,
        monitor_stop_new_active=False,
        runtime_supervision_expected=True,
        runtime_service_ref="runtime-a",
        registered_run_id="run-golden",
    )
    store = create_gateway_store(
        config=cfg,
        gateway_host=host,
        gateway_security_profiles=profiles,
        gateway_readiness_proof=proof,
        expected_run_id="run-golden",
    )
    broker = store.getbroker(expected_run_id="run-golden", require_readiness_proof=True)
    return store, broker, proof, now_ns, state


def _capture_gate(broker, action: str, now_ns: int):
    try:
        allowed = broker.check_gateway_dispatch_preconditions(
            action=action, now_ns=now_ns
        )
        return {"action": action, "allowed": True, "code": None,
                "proof_generation": allowed.proof_generation}
    except LiveCompositionError as exc:
        return {"action": action, "allowed": False, "code": exc.code}


SCENARIOS = {}


def register(name):
    def deco(fn):
        SCENARIOS[name] = fn
        return fn

    return deco


@register("healthy_gate")
def _healthy(tmp_path):
    store, broker, proof, now_ns, state = _setup_gateway(tmp_path)
    return [
        _capture_gate(broker, action, now_ns)
        for action in ("open", "close", "close_today", "cancel")
    ]


@register("gateway_unavailable")
def _gateway_down(tmp_path):
    store, broker, proof, now_ns, state = _setup_gateway(tmp_path)
    expired_ns = proof.expires_at_ns + 1
    return [
        _capture_gate(broker, action, expired_ns)
        for action in ("open", "close", "cancel")
    ]


@register("risk_unavailable")
def _risk_down(tmp_path):
    store, broker, proof, now_ns, state = _setup_gateway(tmp_path)
    fault = GatewayReadinessProof(**{**proof.__dict__, "risk_state": "UNAVAILABLE"})
    store._gateway_readiness_proof = fault
    return [
        _capture_gate(broker, action, now_ns)
        for action in ("open", "close", "cancel")
    ]


@register("monitor_stop_new")
def _monitor_stop_new(tmp_path):
    store, broker, proof, now_ns, state = _setup_gateway(tmp_path)
    fault = GatewayReadinessProof(
        **{**proof.__dict__, "monitor_stop_new_active": True}
    )
    store._gateway_readiness_proof = fault
    return [
        _capture_gate(broker, action, now_ns)
        for action in ("open", "close", "cancel")
    ]


@register("shutdown_summary")
def _shutdown(tmp_path):
    store, broker, proof, now_ns, state = _setup_gateway(tmp_path)
    summary = None
    get_summary = getattr(broker, "get_shutdown_summary", None)
    if callable(get_summary):
        summary = json.loads(json.dumps(get_summary(), sort_keys=True))
    return {"summary": summary}


def main() -> int:
    out_path = Path(
        sys.argv[1] if len(sys.argv) > 1
        else REPO / "tests/iter77/goldens/gateway/i77_04_gateway_golden.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    import tempfile

    ProcessModeFence._reset_for_tests()
    goldens = {}
    for name, scenario in SCENARIOS.items():
        tmp = Path(tempfile.mkdtemp(prefix="i77_04_gw_"))
        ProcessModeFence._reset_for_tests()
        goldens[name] = scenario(tmp)

    out_path.write_text(
        json.dumps(goldens, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(goldens)} gateway scenario goldens to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
