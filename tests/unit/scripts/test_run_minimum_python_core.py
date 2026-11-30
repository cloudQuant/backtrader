"""Contract tests for the CPython 3.11 core compatibility CI harness."""

from __future__ import annotations

import importlib.util
import json
import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "ci" / "run_minimum_python_core.py"
WINDOWS_SMOKE_SCRIPT = ROOT / "scripts" / "ci" / "run_iteration41_ctp_private_windows_smoke.py"

REQUIRED_SUMMARY_RESULTS = {
    "lint": ("LINT_RESULT", "${{ needs.lint.result }}"),
    "test": ("TEST_RESULT", "${{ needs.test.result }}"),
    "cpython311-core-compatibility": (
        "CORE_RESULT",
        "${{ needs['cpython311-core-compatibility'].result }}",
    ),
    "sdk": ("SDK_RESULT", "${{ needs.sdk.result }}"),
    "performance": ("PERFORMANCE_RESULT", "${{ needs.performance.result }}"),
    "wheel-consumer": ("WHEEL_RESULT", "${{ needs['wheel-consumer'].result }}"),
}


def _assert_required_summary_gates(workflow: dict) -> None:
    """Every required job must run and have its result checked by the summary."""
    summary = workflow["jobs"]["test-summary"]
    assert set(REQUIRED_SUMMARY_RESULTS) <= set(summary["needs"])
    assert summary["if"] == "always()"
    step = summary["steps"][0]
    match = re.search(r"for result in\s+(.*?);\s*do", step["run"], re.DOTALL)
    assert match is not None
    for variable, expression in REQUIRED_SUMMARY_RESULTS.values():
        assert step["env"].get(variable) == expression
        assert f'"${variable}"' in match.group(1)
    assert '[ "$result" != "success" ]' in step["run"]
    assert "exit 1" in step["run"]


def _load_harness():
    specification = importlib.util.spec_from_file_location("minimum_python_core_harness", SCRIPT)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_cpython311_harness_targets_current_core_contracts_only() -> None:
    harness = _load_harness()

    command = harness.build_pytest_command("python3.11")

    assert command[:6] == ["python3.11", "-m", "pytest", "-q", "-p", "no:asyncio"]
    assert command[6:] == [
        "tests/unit/core/test_errors.py",
        "tests/unit/core/test_store.py",
        "tests/unit/scripts/test_run_minimum_python_core.py",
    ]
    assert all((ROOT / target).is_file() for target in command[6:])
    assert all("tests/unit/runtime/" not in target for target in command[6:])
    assert all("bt_api" not in target for target in command[6:])


def test_retired_runtime_is_absent_from_active_source() -> None:
    harness = _load_harness()

    assert harness._retired_runtime_paths_present() == []
    assert not (ROOT / "backtrader_runtime").exists()
    assert not (ROOT / "backtrader" / "runtime").exists()


@pytest.mark.parametrize(
    "relative_path",
    (
        "backtrader_runtime",
        "backtrader_runtime.py",
        "backtrader/runtime",
        "backtrader/runtime.py",
    ),
)
def test_retired_runtime_guard_detects_real_temporary_source_paths(
    tmp_path: Path, relative_path: str
) -> None:
    harness = _load_harness()
    retired_path = tmp_path / relative_path
    if relative_path.endswith(".py"):
        retired_path.parent.mkdir(parents=True, exist_ok=True)
        retired_path.write_text("# retired import path\n", encoding="utf-8")
    else:
        retired_path.mkdir(parents=True)

    assert harness._retired_runtime_paths_present(tmp_path) == [relative_path]


def test_retired_runtime_reappearance_stops_before_pytest(tmp_path: Path, monkeypatch) -> None:
    harness = _load_harness()
    output = tmp_path / "cpython311-core-compatibility.json"
    monkeypatch.setattr(harness, "_is_cpython311", lambda: True)
    monkeypatch.setattr(
        harness, "_retired_runtime_paths_present", lambda: ["backtrader_runtime"]
    )
    monkeypatch.setattr(
        harness,
        "_interpreter_metadata",
        lambda: {
            "implementation": "CPython",
            "version": "3.11.0",
            "executable": "python",
            "platform": "test-platform",
        },
    )

    def unexpected_pytest(*args, **kwargs):
        raise AssertionError("pytest must not run while the retired source path is present")

    monkeypatch.setattr(harness.subprocess, "run", unexpected_pytest)

    status = harness.main(["--output", str(output)])

    assert status == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "FAILED_RETIRED_RUNTIME_SOURCE_PRESENT"
    assert payload["execution_performed"] is False
    assert payload["retired_runtime_source_paths_present"] == ["backtrader_runtime"]


def test_print_command_never_claims_that_cpython311_tests_were_executed(
    tmp_path: Path,
) -> None:
    harness = _load_harness()
    output = tmp_path / "cpython311-core-compatibility.json"

    status = harness.main(["--print-command", "--output", str(output)])

    assert status == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "COMMAND_READY"
    assert payload["execution_performed"] is False
    assert payload["required_interpreter"] == "CPython 3.11"
    assert payload["scope"] == "cpython311_backtrader_core_compatibility_runtime_removal_no_sdk"
    assert payload["retired_runtime_source_paths_present"] == []
    assert payload["managed_sdk_exclusions"]


def test_wrong_interpreter_is_recorded_as_not_executed(tmp_path: Path, monkeypatch) -> None:
    harness = _load_harness()
    output = tmp_path / "cpython311-core-compatibility.json"
    monkeypatch.setattr(harness, "_is_cpython311", lambda: False)

    status = harness.main(["--output", str(output)])

    assert status == 2
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "NOT_EXECUTED_UNSUPPORTED_INTERPRETER"
    assert payload["execution_performed"] is False


def test_ci_workflow_requires_core_compatibility_and_release_wheel_jobs() -> None:
    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    job_start = workflow.index("  cpython311-core-compatibility:")
    job_end = workflow.index("\n  sdk:", job_start)
    job = workflow[job_start:job_end]

    assert "name: Backtrader Core Compatibility CPython 3.11" in job
    assert "runs-on: ubuntu-22.04" in job
    assert "python-version: '3.11'" in job
    assert "sys.version_info[:2] == (3, 11)" in job
    assert "run_minimum_python_core.py" in job
    assert "python -m pip install -e ." in job
    assert "cpython311-core-compatibility.json" in job
    _assert_required_summary_gates(yaml.safe_load(workflow))
    assert "needs['cpython311-core-compatibility'].result" in workflow
    assert "needs['wheel-consumer'].result" in workflow
    assert "verify_release_wheel.py" in workflow


@pytest.mark.parametrize("required_job", REQUIRED_SUMMARY_RESULTS)
@pytest.mark.parametrize("missing_part", ["dependency", "result", "result_check"])
def test_ci_summary_contract_rejects_missing_required_gate(required_job, missing_part):
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    )
    workflow = deepcopy(workflow)
    summary = workflow["jobs"]["test-summary"]
    variable, _ = REQUIRED_SUMMARY_RESULTS[required_job]
    if missing_part == "dependency":
        summary["needs"].remove(required_job)
    elif missing_part == "result":
        del summary["steps"][0]["env"][variable]
    else:
        summary["steps"][0]["run"] = summary["steps"][0]["run"].replace(
            f'"${variable}"', '"$UNRELATED_RESULT"'
        )
    with pytest.raises(AssertionError):
        _assert_required_summary_gates(workflow)


def test_ci_workflow_has_no_archived_runtime_collectors() -> None:
    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    harness = _load_harness()

    assert "tests/unit/runtime/" not in workflow
    assert "iteration41-posix-runtime-directory:" not in workflow
    assert "iteration41-ctp-private-windows-smoke:" not in workflow
    assert "run_iteration41_ctp_private_windows_smoke.py" not in workflow
    assert WINDOWS_SMOKE_SCRIPT.is_file()
    assert "retained Iteration 41 Windows smoke helper is historical" in harness.__doc__
    assert "is not invoked by the active CI workflow" in harness.__doc__
