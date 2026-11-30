"""Negative controls for isolated candidate payload verification."""

import ast
import importlib.util
from pathlib import Path
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "release_combination", ROOT / "scripts/ci/verify_release_combination.py"
)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def test_installed_payload_must_equal_supplied_wheel(tmp_path):
    wheel = tmp_path / "candidate.whl"
    site = tmp_path / "site"
    (site / "sdk").mkdir(parents=True)
    (site / "sdk/module.py").write_bytes(b"value = 42\n")
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("sdk/module.py", b"value = 42\n")
        archive.writestr("sdk-1.dist-info/METADATA", b"Name: sdk\n")
    assert list(module.verify_installed_payload(wheel, site)) == ["sdk/module.py"]
    (site / "sdk/module.py").write_bytes(b"value = 43\n")
    with pytest.raises(RuntimeError, match="installed member mismatch"):
        module.verify_installed_payload(wheel, site)
    (site / "sdk/module.py").unlink()
    with pytest.raises(RuntimeError, match="installed member missing"):
        module.verify_installed_payload(wheel, site)


def test_unsafe_or_unsupported_wheel_member_rejected(tmp_path):
    wheel = tmp_path / "candidate.whl"
    site = tmp_path / "site"
    site.mkdir()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("../outside.py", b"bad")
    with pytest.raises(RuntimeError, match="unsupported wheel member"):
        module.verify_installed_payload(wheel, site)


def test_live_extra_declares_state_runtime_and_matched_sdk():
    tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"))
    setup = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "setup"
    )
    values = {
        arg.arg: ast.literal_eval(arg.value)
        for arg in setup.keywords
        if arg.arg in ("extras_require", "install_requires")
    }
    assert "bt-api-runtime>=0.4.0" in values["extras_require"]["live"]
    assert "bt-api-py>=0.16.0.dev65" in values["extras_require"]["live"]
    assert "bt-api-py>=0.16.0.dev65" in values["extras_require"]["execution"]
    assert not any("bt-api-runtime" in item.lower() for item in values["install_requires"])
