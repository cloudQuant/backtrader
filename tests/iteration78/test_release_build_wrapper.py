"""Non-destructive argument checks for the offline candidate builder."""

from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/build_release_candidate_local.sh"
COMMIT = "a" * 40


def test_requires_explicit_commit_wheelhouse_and_output():
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 2
    assert "WHEELHOUSE" in result.stderr


def test_refuses_existing_output_without_touching_it(tmp_path):
    wheelhouse = tmp_path / "wheels"
    wheelhouse.mkdir()
    output = tmp_path / "existing"
    output.mkdir()
    marker = output / "keep"
    marker.write_text("prior evidence", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(SCRIPT), COMMIT, str(wheelhouse), str(output)], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert marker.read_text(encoding="utf-8") == "prior evidence"
    assert list(output.iterdir()) == [marker]


def test_missing_wheelhouse_does_not_create_output(tmp_path):
    output = tmp_path / "new-output"
    result = subprocess.run(
        ["bash", str(SCRIPT), COMMIT, str(tmp_path / "missing"), str(output)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not output.exists()
