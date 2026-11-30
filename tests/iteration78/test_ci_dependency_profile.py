"""Contracts for the pinned optional-SDK profile in full-suite CI jobs."""

from __future__ import annotations

import ast
import copy
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/test.yml"
REQUIREMENTS = ROOT / "requirements-ci-sdk.txt"
FULL_JOBS = ("test", "sdk", "performance", "coverage")
PREFLIGHT_IMPORTS = {
    "bt_api_py", "bt_api_base", "bt_api_binance", "bt_api_okx", "bt_api_ctp",
    "bt_api_runtime", "bt_api_run_contracts", "bt_api_execution", "bt_api_gateway",
    "bt_api_transport_zmq", "zmq", "spdlog",
}


def _run_commands(job):
    return "\n".join(step.get("run", "") for step in job["steps"])


def _assert_profile(workflow, requirements):
    for name in FULL_JOBS:
        commands = _run_commands(workflow["jobs"][name])
        assert re.search(
            r'python\s+-m\s+pip\s+install\s+-e\s+["\']\.\[dev\]["\']\s+-r\s+requirements-ci-sdk\.txt',
            commands,
        ), f"{name} lacks the pinned acceptance profile"
    for pin in ("bt-api-execution==0.2.0", "bt-api-gateway==0.2.0.dev64", "bt-api-transport-zmq==0.1.0"):
        assert pin in requirements.splitlines()
    for name in ("cpython311-core-compatibility", "wheel-consumer"):
        assert not re.search(r"-r\s+requirements-ci-sdk\.txt", _run_commands(workflow["jobs"][name]))


def _preflight_imports(job):
    commands = _run_commands(job)
    imports = set()
    for script in re.findall(r'python\s+-c\s+"([^"]+)"', commands):
        for node in ast.walk(ast.parse(script)):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
    return imports


def _load():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")), REQUIREMENTS.read_text(encoding="utf-8")


def test_full_suite_jobs_install_pinned_sdk_and_core_lanes_stay_independent():
    workflow, requirements = _load()
    _assert_profile(workflow, requirements)
    for name in ("test", "sdk"):
        assert PREFLIGHT_IMPORTS <= _preflight_imports(workflow["jobs"][name])
    for pin in (
        "bt_api_py==0.16.0.dev65", "bt_api_base==0.16.0.dev64",
        "bt_api_ctp==2.1.0.dev64", "bt-api-runtime==0.4.0",
        "bt-api-run-contracts==0.3.0", "spdlog==2.0.6",
        "bt_api_okx @ https://github.com/cloudQuant/bt_api_okx/archive/6670a600fa4cfcd8e9c49c3e0d955e581160280d.tar.gz",
        "bt_api_binance @ https://github.com/cloudQuant/bt_api_binance/archive/e34b22e21e3e37502f87240aa203c1685efacdd6.tar.gz",
    ):
        assert pin in requirements.splitlines()


@pytest.mark.parametrize("job", FULL_JOBS)
def test_profile_contract_rejects_missing_job_profile(job):
    workflow, requirements = _load()
    workflow = copy.deepcopy(workflow)
    for step in workflow["jobs"][job]["steps"]:
        if "run" in step:
            step["run"] = step["run"].replace(" -r requirements-ci-sdk.txt", "")
    with pytest.raises(AssertionError, match="lacks the pinned acceptance profile"):
        _assert_profile(workflow, requirements)


def test_profile_contract_rejects_missing_required_sdk_pin():
    workflow, requirements = _load()
    for pin in ("bt-api-execution==0.2.0", "bt-api-gateway==0.2.0.dev64", "bt-api-transport-zmq==0.1.0"):
        with pytest.raises(AssertionError):
            _assert_profile(workflow, requirements.replace(pin + "\n", ""))


def test_matrix_and_mandatory_summary_are_preserved():
    workflow, _ = _load()
    jobs = workflow["jobs"]
    matrix = jobs["test"]["strategy"]["matrix"]
    os_options = [json.loads(value) for value in re.findall(r"'([^']+)'", matrix["os"]) if value.startswith("[")]
    version_options = [json.loads(value) for value in re.findall(r"'([^']+)'", matrix["python-version"]) if value.startswith("[")]
    assert os_options == [["ubuntu-latest"], ["ubuntu-latest", "macos-latest", "windows-latest"]]
    assert version_options == [["3.11"], ["3.11", "3.12", "3.13"]]
    commands = _run_commands(jobs["test"])
    assert 'pytest tests/ -m "not slow and not performance"' in commands
    assert 'pytest tests/ -m "not performance"' in commands
    assert "--ignore" not in commands
    summary = jobs["test-summary"]
    required = {"lint", "test", "cpython311-core-compatibility", "sdk", "performance", "wheel-consumer"}
    assert required <= set(summary["needs"])
    assert summary["if"] == "always()"
    step = summary["steps"][0]
    assert len(step["env"]) >= len(required)
    for expression in step["env"].values():
        assert ".result" in expression
    assert '[ "$result" != "success" ]' in step["run"] and "exit 1" in step["run"]


def _assert_dev_test_dependencies(metadata):
    from packaging.requirements import Requirement

    core = {Requirement(item).name.lower() for item in metadata["install_requires"]}
    dev = {Requirement(item).name.lower() for item in metadata["extras_require"]["dev"]}
    assert {"networkx", "pyarrow"} <= dev
    assert not {"networkx", "pyarrow"} & core


def test_direct_test_dependencies_are_in_dev_not_core(monkeypatch):
    import runpy
    import setuptools

    captured = {}
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: captured.update(kwargs))
    runpy.run_path(str(ROOT / "setup.py"))
    _assert_dev_test_dependencies(captured)
    for missing in ("networkx", "pyarrow"):
        candidate = copy.deepcopy(captured)
        candidate["extras_require"]["dev"].remove(missing)
        with pytest.raises(AssertionError):
            _assert_dev_test_dependencies(candidate)
