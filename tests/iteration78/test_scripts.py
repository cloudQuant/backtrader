"""Isolated regressions for iteration 78 script safety fixes."""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import clean_a_stock_daily_columns as clean
from scripts import refresh_strategy_durations as durations
from scripts import run_tests_with_timeout as runner
from scripts import sync_and_test

ROOT = Path(__file__).resolve().parents[2]


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def test_branch_tests_keep_dirty_checkout_and_existing_stashes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "master")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    (repo / "sample.py").write_text("print('ok')\n")
    (repo / "tracked").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "branch", "origin")
    (repo / "tracked").write_text("stash\n")
    git(repo, "stash", "push", "-m", "unrelated")
    (repo / "tracked").write_text("staged\n")
    git(repo, "add", "tracked")
    (repo / "tracked").write_text("unstaged\n")
    (repo / "untracked").write_text("keep")
    before = git(repo, "status", "--porcelain=v1")
    stash = git(repo, "stash", "list")
    index = (repo / ".git/index").read_bytes()
    monkeypatch.setattr(sync_and_test, "get_git_root", lambda: str(repo))
    assert sync_and_test.sync_and_test("sample.py", str(tmp_path / "logs"))
    logs = list((tmp_path / "logs").glob("*.log"))
    assert len(logs) == 2
    for log in logs:
        text = log.read_text()
        assert "Branch:" in text and "Commit:" in text
        assert f"Source: {repo / 'sample.py'}" in text
        assert "Command (JSON argv):" in text and "Exit code: 0" in text
    assert git(repo, "status", "--porcelain=v1") == before
    assert git(repo, "stash", "list") == stash
    assert (repo / ".git/index").read_bytes() == index
    assert git(repo, "branch", "--show-current").strip() == "master"
    assert (repo / "tracked").read_text() == "unstaged\n"
    (repo / "sample.py").write_text("raise SystemExit(5)\n")
    assert not sync_and_test.sync_and_test("sample.py", str(tmp_path / "logs"))
    assert not sync_and_test.sync_and_test("missing.py", str(tmp_path / "logs"))
    assert git(repo, "stash", "list") == stash
    assert (repo / ".git/index").read_bytes() == index


def test_timeout_runner_uses_repo_and_interpreter(monkeypatch):
    monkeypatch.setattr(runner, "parse_args", lambda: SimpleNamespace(path="tests", workers=1, timeout=3, verbose=False, filter="foo or bar"))
    calls = []
    monkeypatch.setattr(runner.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)) or SimpleNamespace(returncode=0))
    assert runner.main() == 0
    cmd, kw = calls[0]
    assert cmd[0] == sys.executable
    assert cmd[cmd.index("-k") + 1] == "foo or bar"
    assert kw["cwd"] == ROOT


def test_bash_filter_is_a_single_argument(tmp_path):
    script = (ROOT / "scripts/run_tests.sh").read_text()
    fake = tmp_path / "pytest-fake"
    capture = tmp_path / "args"
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
    fake.chmod(0o755)
    script = script.replace('/Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python -m pytest', str(fake))
    copy = tmp_path / "run.sh"
    copy.write_text(script)
    result = subprocess.run(["bash", str(copy), "-k", "foo or bar"], env={**os.environ, "CAPTURE": str(capture)}, capture_output=True, text=True)
    assert result.returncode == 0
    args = capture.read_text().splitlines()
    assert args[args.index("-k") + 1] == "foo or bar"


def test_cleaner_never_deletes_existing_staging_or_source(tmp_path, monkeypatch):
    source = tmp_path / "target.tmp"
    source.mkdir()
    (source / "sentinel").write_text("retain")
    monkeypatch.setattr(sys, "argv", ["clean", "--source", str(source), "--target", str(tmp_path / "target")])
    with pytest.raises(FileNotFoundError):
        clean.main()
    assert (source / "sentinel").read_text() == "retain"
    nested = source / "child"
    monkeypatch.setattr(sys, "argv", ["clean", "--source", str(source), "--target", str(nested)])
    with pytest.raises(SystemExit, match="overlap"):
        clean.main()
    assert (source / "sentinel").read_text() == "retain"


def test_duration_log_requires_entire_collected_suite():
    a = "tests/functional/strategies/test_a.py::test_a"
    b = "tests/functional/strategies/test_b.py::test_b"
    one = f"0.1s call {a}\n1 passed in 0.2s\n"
    with pytest.raises(ValueError, match="missing"):
        durations.parse_complete_log(one, {a, b})
    full = f"0.1s call {a}\n0.2s call {b}\n2 passed in 0.3s\n"
    assert len(durations.parse_complete_log(full, {a, b})) == 2
    with pytest.raises(ValueError):
        durations.parse_complete_log(full.replace("2 passed", "2 passed, 1 deselected"), {a, b})
    with pytest.raises(ValueError):
        durations.parse_complete_log(full.rsplit("\n", 2)[0], {a, b})


def test_windows_runner_has_no_shared_pytest_cleanup():
    text = (ROOT / "scripts/run_tests.bat").read_text()
    assert 'pytest-of-%USERNAME%' not in text
    assert text.index('set PYTEST_EXIT_CODE=%errorlevel%') < text.index('rd /s /q "%BASETEMP%"')
    assert 'exit $LASTEXITCODE' in text


def test_release_tests_are_mandatory_and_failure_stops(tmp_path):
    repo = tmp_path / "project"
    (repo / "scripts").mkdir(parents=True)
    (repo / "backtrader").mkdir()
    (repo / "tests").mkdir()
    (repo / "backtrader/version.py").write_text('__version__ = "1.0.0"\n')
    (repo / "scripts/release.sh").write_bytes((ROOT / "scripts/release.sh").read_bytes())
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    git_stub = fakebin / "git"
    git_stub.write_text('#!/bin/bash\necho "$*" >> "$CALL_LOG"\nexit 0\n')
    git_stub.chmod(0o755)
    py_stub = fakebin / "fake_python"
    py_stub.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$PY_ARGS"\nexit 5\n')
    py_stub.chmod(0o755)
    calls = tmp_path / "git_calls"
    py_args = tmp_path / "py_args"
    result = subprocess.run(["bash", str(repo / "scripts/release.sh"), "2.2.0"],
        env={**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
             "PYTHON": str(py_stub), "CALL_LOG": str(calls), "PY_ARGS": str(py_args)},
        input="", capture_output=True, text=True)
    assert result.returncode != 0
    assert str(repo / "tests") in py_args.read_text().splitlines()
    assert "commit" not in calls.read_text()
    assert "push" not in calls.read_text()


def test_markdown_preserves_code_links_and_fences(tmp_path):
    from scripts.clean_markdown import MarkdownCleaner
    path = tmp_path / "doc.md"
    protected = '```python\nprint("中文abc")\n```\n[链接](docs/迭代78-计划.md)\n`中文abc` https://example.com/中文78\n'
    path.write_text('#标题\n中文abc\n' + protected, encoding="utf-8")
    changed, _ = MarkdownCleaner().clean_file(path)
    assert changed
    actual = path.read_text(encoding="utf-8")
    assert actual.startswith('# 标题\n中文 abc\n')
    assert actual.endswith(protected)


def test_inline_timeout_keeps_original_file(tmp_path, monkeypatch):
    from scripts import inline_regression_tests as inline
    strategy = tmp_path / "strategy"
    strategy.mkdir()
    for name, content in {"config.yaml": "{}", "expected.json": "{}", "run.py": "pass", "strategy_a.py": "pass", "test_case.py": "ORIGINAL\n"}.items():
        (strategy / name).write_text(content)
    monkeypatch.setattr(inline, "capture_metrics_via_run", lambda *_: {"value": 1})
    monkeypatch.setattr(inline, "build_inlined_test", lambda **_: "REPLACEMENT\n")
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 300)
    monkeypatch.setattr(inline.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        inline.inline_one(strategy)
    assert (strategy / "test_case.py").read_bytes() == b"ORIGINAL\n"
    assert (strategy / "run.py").exists()
    assert not list(strategy.glob("test_inline_candidate_*.py"))


def test_branch_comparison_requires_new_result_and_restores_previous(tmp_path, monkeypatch):
    from scripts import run_strategy_branch_compare as compare
    strategy = tmp_path / "strategy"
    strategy.mkdir()
    (strategy / "run.py").write_text("pass")
    result_file = strategy / "backtest_result.json"
    result_file.write_text('{"old": true}')
    monkeypatch.setattr(compare, "run_command", lambda *a, **k: (0, "", 0.0))
    result = compare.run_branch(main_root=tmp_path, source_root=tmp_path, branch="master", label="master",
        run_rel=Path("strategy/run.py"), output_dir=tmp_path / "out", python_exe=sys.executable,
        timeout=10, install_timeout=10, skip_install=True, dry_run=False, keep_result=False,
        copy_target_to_worktree=False, extra_env={}, run_args=[])
    assert "did not create" in result.error
    assert result.result_hash is None
    assert result_file.read_text() == '{"old": true}'


def test_branch_comparison_uses_only_fresh_successful_output(tmp_path, monkeypatch):
    from scripts import run_strategy_branch_compare as compare
    strategy = tmp_path / "strategy"
    strategy.mkdir()
    (strategy / "run.py").write_text("pass")
    result_file = strategy / "backtest_result.json"
    result_file.write_text('{"old": true}')
    result_file.chmod(0o600)
    old_stat = result_file.stat()
    def execute(*args, **kwargs):
        result_file.write_text('{"new": true}')
        return 0, "", 0.0
    monkeypatch.setattr(compare, "run_command", execute)
    result = compare.run_branch(main_root=tmp_path, source_root=tmp_path, branch="master", label="master",
        run_rel=Path("strategy/run.py"), output_dir=tmp_path / "out", python_exe=sys.executable,
        timeout=10, install_timeout=10, skip_install=True, dry_run=False, keep_result=False,
        copy_target_to_worktree=False, extra_env={}, run_args=[])
    assert result.error == ""
    assert Path(result.result_json).read_text() == '{"new": true}'
    assert result_file.read_text() == '{"old": true}'
    assert result_file.stat().st_ino == old_stat.st_ino
    assert result_file.stat().st_mode & 0o777 == 0o600


def test_cleaner_uses_private_staging_and_keeps_previous_directory(tmp_path, monkeypatch):
    import hashlib
    import json
    source, target = tmp_path / "source", tmp_path / "target"
    (source / "_metadata").mkdir(parents=True)
    stale = tmp_path / "target.tmp"
    stale.mkdir()
    (stale / "sentinel").write_text("retain")
    data = (",".join(clean.SOURCE_COLUMNS) + "\n" + ",".join("1" for _ in clean.SOURCE_COLUMNS) + "\n").encode()
    (source / "stock.csv").write_bytes(data)
    (source / "_metadata/calendar.csv").write_text("date\n")
    manifest = {"output": {"symbols": [{"file": "stock.csv", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "rows": 1}], "csv_file_count": 1, "daily_rows": 1, "observed_calendar_csv": "_metadata/calendar.csv"}}
    (source / "_metadata/manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(sys, "argv", ["clean", "--source", str(source), "--target", str(target)])
    original = clean._project_file
    monkeypatch.setattr(clean, "_project_file", lambda *args: (_ for _ in ()).throw(ValueError("fault")))
    with pytest.raises(ValueError, match="fault"):
        clean.main()
    assert not target.exists()
    assert not list(tmp_path.glob(".target.*.tmp"))
    assert (stale / "sentinel").read_text() == "retain"
    monkeypatch.setattr(clean, "_project_file", original)
    assert clean.main() == 0
    assert (target / "stock.csv").exists()
    assert (source / "stock.csv").read_bytes() == data
    assert (stale / "sentinel").read_text() == "retain"


def test_multiline_markdown_link_target_remains_unchanged(tmp_path):
    from scripts.clean_markdown import MarkdownCleaner
    path = tmp_path / "doc.md"
    content = '[链接](\ndocs/迭代78-计划.md\n)\n'
    path.write_text(content)
    MarkdownCleaner().clean_file(path)
    assert path.read_text() == content


def test_inline_success_replaces_only_after_verification(tmp_path, monkeypatch):
    from scripts import inline_regression_tests as inline
    strategy = tmp_path / "strategy"
    strategy.mkdir()
    for name, content in {"config.yaml": "{}", "expected.json": "{}", "run.py": "pass", "strategy_a.py": "pass", "test_case.py": "ORIGINAL\n"}.items():
        (strategy / name).write_text(content)
    monkeypatch.setattr(inline, "REPO", tmp_path)
    monkeypatch.setattr(inline, "capture_metrics_via_run", lambda *_: {"value": 1})
    monkeypatch.setattr(inline, "build_inlined_test", lambda **_: "REPLACEMENT\n")
    def verify(args, **kwargs):
        assert (strategy / "test_case.py").read_text() == "ORIGINAL\n"
        assert Path(args[-1]).read_text() == "REPLACEMENT\n"
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(inline.subprocess, "run", verify)
    assert inline.inline_one(strategy)[0]
    assert (strategy / "test_case.py").read_text() == "REPLACEMENT\n"
    assert not list(strategy.glob("test_inline_candidate_*.py"))


@pytest.mark.parametrize("symlink_parent", [True, False])
def test_branch_copy_rejects_worktree_symlinks(tmp_path, monkeypatch, symlink_parent):
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    sentinel = outside / "sample.py"
    sentinel.write_text("SENTINEL\n")
    git(repo, "init", "-b", "master")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    if symlink_parent:
        (repo / "cases").symlink_to(outside, target_is_directory=True)
    else:
        (repo / "cases").mkdir()
        (repo / "cases/sample.py").symlink_to(sentinel)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "branch with symlink")
    git(repo, "checkout", "-b", "origin")
    if symlink_parent:
        (repo / "cases").unlink()
        (repo / "cases").mkdir()
    else:
        (repo / "cases/sample.py").unlink()
    (repo / "cases/sample.py").write_text("print('safe')\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "normal test")
    monkeypatch.setattr(sync_and_test, "get_git_root", lambda: str(repo))
    assert not sync_and_test.sync_and_test("cases/sample.py", str(tmp_path / "logs"))
    assert sentinel.read_text() == "SENTINEL\n"
    assert git(repo, "status", "--porcelain") == ""


def test_run_log_includes_branch_source_and_command(tmp_path):
    from scripts import run_test_with_log
    script = tmp_path / "example.py"
    script.write_text("print('hello')\n")
    code, path = run_test_with_log.run_with_logging(str(script), str(tmp_path / "logs"), "audit-branch")
    assert code == 0
    log = Path(path).read_text()
    assert "Branch: audit-branch" in log
    assert f"Source: {script}" in log
    assert "Command (JSON argv):" in log
    assert "Working directory:" in log
    assert "Exit code: 0" in log


def test_cleaner_refuses_dangling_target_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.symlink_to(tmp_path / "missing", target_is_directory=True)
    monkeypatch.setattr(sys, "argv", ["clean", "--source", str(tmp_path / "source"), "--target", str(target)])
    with pytest.raises(SystemExit, match="target already exists"):
        clean.main()
    assert target.is_symlink()
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("target_kind", ["empty_directory", "directory", "dangling_symlink"])
def test_publish_without_replace_rejects_racing_target(tmp_path, target_kind):
    staging, target = tmp_path / "staging", tmp_path / "target"
    staging.mkdir()
    (staging / "generated").write_text("new")
    if target_kind == "dangling_symlink":
        target.symlink_to(tmp_path / "absent", target_is_directory=True)
    else:
        target.mkdir()
        if target_kind == "directory":
            (target / "sentinel").write_text("retain")
    with pytest.raises(FileExistsError):
        clean._publish_without_replace(staging, target)
    if target_kind == "directory":
        assert (target / "sentinel").read_text() == "retain"
    elif target_kind == "dangling_symlink":
        assert target.is_symlink()
    else:
        assert target.is_dir() and not list(target.iterdir())
    assert (staging / "generated").read_text() == "new"
