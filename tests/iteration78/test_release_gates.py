"""Release gate regressions using only synthetic artifacts and installers."""

import base64
import csv
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/verify_release_wheel.py"
SPEC = importlib.util.spec_from_file_location("release_verifier", SCRIPT)
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


def wheel_with_metadata(
    path, source, *, flat=False, extra=None, changed=False, bad_record=False, declared=None
):
    prefix = "back_trader_python-2.2.0.dist-info/"
    licenses = ["LICENSE", "nested/LICENSE-OTHER"]
    for name in licenses:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"source {name}".encode())
    files = {
        prefix + "METADATA": (
            "Metadata-Version: 2.4\nName: back-trader-python\nVersion: 2.2.0\n"
            + "".join(f"License-File: {name}\n" for name in (declared or licenses))
            + "\n"
        ).encode(),
        prefix + "WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    for name in licenses:
        files[prefix + ("" if flat else "licenses/") + name] = (source / name).read_bytes()
    if changed:
        files[prefix + ("" if flat else "licenses/") + "LICENSE"] = b"tampered"
    if extra:
        files[prefix + extra] = b"surprise"
    rows = []
    for name, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        rows.append((name, "sha256=" + ("bad" if bad_record else digest), str(len(content))))
    rows.append((prefix + "RECORD", "", ""))
    record = io.StringIO(newline="")
    csv.writer(record, lineterminator="\n").writerows(rows)
    files[prefix + "RECORD"] = record.getvalue().encode()
    with zipfile.ZipFile(path, "w") as wheel:
        for name, content in files.items():
            wheel.writestr(name, content)
    return prefix.rstrip("/")


@pytest.mark.parametrize("flat", [False, True])
def test_declared_license_files_checked_and_hashed(tmp_path, flat):
    source = tmp_path / "source"
    wheel = tmp_path / "x.whl"
    root = wheel_with_metadata(wheel, source, flat=flat)
    with zipfile.ZipFile(wheel) as archive:
        verifier._validate_archive_members(archive.infolist())
        verifier._verify_dist_info(archive, archive.infolist(), root, "2.2.0", source)


@pytest.mark.parametrize("kwargs, error", [
    ({"changed": True}, "does not match checkout"),
    ({"extra": "licenses/unlisted"}, "Unexpected wheel metadata"),
    ({"bad_record": True}, "RECORD digest or size mismatch"),
    ({"declared": ["../LICENSE"]}, "Unsafe License-File path"),
])
def test_bad_license_or_record_rejected(tmp_path, kwargs, error):
    source = tmp_path / "source"
    wheel = tmp_path / "x.whl"
    root = wheel_with_metadata(wheel, source, **kwargs)
    with zipfile.ZipFile(wheel) as archive, pytest.raises(AssertionError, match=error):
        verifier._verify_dist_info(archive, archive.infolist(), root, "2.2.0", source)


@pytest.mark.parametrize("pip_status,pytest_status,expected", [(0, 0, 0), (0, 7, 7), (5, 0, 1)])
def test_unix_installer_propagates_test_failures_and_keeps_existing_files(
    tmp_path, pip_status, pytest_status, expected
):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/install_unix.sh", root / "scripts/install_unix.sh")
    for name in ("logs/retained.log", "nested/other.log", "build/keep", "backtrader.egg-info/keep", ".benchmarks/keep"):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("keep")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, status in (("pip", pip_status), ("pytest", pytest_status)):
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\nexit {status}\n")
        stub.chmod(0o755)
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(["bash", str(root / "scripts/install_unix.sh")], env=env, capture_output=True, text=True)
    assert result.returncode == expected
    assert ("Installation and setup completed successfully!" in result.stdout) == (expected == 0)
    for name in ("logs/retained.log", "nested/other.log", "build/keep", "backtrader.egg-info/keep", ".benchmarks/keep"):
        assert (root / name).read_text() == "keep"


def test_release_workflow_publishes_only_same_run_verified_artifact():
    yaml = pytest.importorskip("yaml")
    publish = yaml.load((ROOT / ".github/workflows/publish-pypi.yml").read_text(), Loader=yaml.BaseLoader)
    tests = yaml.load((ROOT / ".github/workflows/test.yml").read_text(), Loader=yaml.BaseLoader)
    jobs = publish["jobs"]
    assert "workflow_call" in tests["on"]
    assert jobs["tests"]["uses"] == "./.github/workflows/test.yml"
    assert jobs["build"]["needs"] == "tests"
    assert set(jobs["consumer"]["needs"]) == {"tests", "build"}
    assert set(jobs["publish"]["needs"]) == {"tests", "build", "consumer"}
    for job in ("build", "consumer"):
        checkout = next(step for step in jobs[job]["steps"] if step.get("uses") == "actions/checkout@v4")
        assert checkout["with"]["ref"] == "${{ github.sha }}"
    artifact = "release-candidate-${{ github.run_id }}-${{ github.run_attempt }}"
    for job, action in (("build", "actions/upload-artifact@v4"), ("consumer", "actions/download-artifact@v4"), ("publish", "actions/download-artifact@v4")):
        step = next(s for s in jobs[job]["steps"] if s.get("uses") == action)
        assert step["with"]["name"] == artifact
    assert "sha256sum --check SHA256SUMS" in str(jobs["consumer"]["steps"])
    assert "sha256sum --check SHA256SUMS" in str(jobs["publish"]["steps"])
    assert "candidate/dist/" == jobs["publish"]["steps"][-1]["with"]["packages-dir"]


def test_windows_installer_preserves_existing_logs():
    script = (ROOT / "scripts/install_win.bat").read_text().lower()
    assert "del /s /q *.log" not in script
    assert "rd /s /q logs" not in script


@pytest.mark.parametrize("failed_job", [
    "LINT_RESULT", "TEST_RESULT", "CORE_RESULT", "SDK_RESULT", "PERFORMANCE_RESULT", "WHEEL_RESULT"
])
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_test_summary_rejects_each_non_success_result(failed_job, result):
    yaml = pytest.importorskip("yaml")
    workflow = yaml.load((ROOT / ".github/workflows/test.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["test-summary"]
    assert job["if"] == "always()"
    assert set(job["needs"]) == {
        "lint", "test", "cpython311-core-compatibility", "sdk", "performance", "wheel-consumer"
    }
    step = job["steps"][0]
    env = dict(os.environ, **{key: "success" for key in step["env"]})
    assert subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True).returncode == 0
    env[failed_job] = result
    assert subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True).returncode != 0


@pytest.mark.parametrize("change", ["none", "wheel", "sdist", "missing", "extra", "stale"])
def test_publish_step_rechecks_downloaded_candidate(tmp_path, change):
    yaml = pytest.importorskip("yaml")
    if not shutil.which("sha256sum") or not shutil.which("bash"):
        pytest.skip("release job runs on Ubuntu and requires sha256sum and bash")
    workflow = yaml.load((ROOT / ".github/workflows/publish-pypi.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["publish"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == "Verify artifact identity")
    candidate = tmp_path / "candidate"
    dist = candidate / "dist"
    dist.mkdir(parents=True)
    wheel, sdist = dist / "project.whl", dist / "project.tar.gz"
    wheel.write_bytes(b"tested wheel")
    sdist.write_bytes(b"tested sdist")
    manifest = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  dist/{path.name}\n"
        for path in (wheel, sdist)
    )
    (candidate / "SHA256SUMS").write_text(manifest)
    if change == "wheel":
        wheel.write_bytes(b"different wheel")
    elif change == "sdist":
        sdist.write_bytes(b"different sdist")
    elif change == "missing":
        wheel.unlink()
    elif change == "extra":
        (dist / "unverified.whl").write_bytes(b"different")
    elif change == "stale":
        (candidate / "SHA256SUMS").write_text(manifest.replace("project.whl", "old.whl"))
    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True)
    assert (result.returncode == 0) == (change == "none")
