"""Exercise Backtrader's timeout profile in genuinely separate pytest runs."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def isolated_suite(tmp_path):
    """Copy only the project plugin into a disposable, config-free test tree."""
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_probe.py").write_text(
        textwrap.dedent("""\
            import os
            from pathlib import Path
            import threading
            import time

            def test_fast(pytestconfig):
                has_plugin = any(
                    getattr(plugin, '__name__', None) == 'pytest_timeout'
                    for plugin in pytestconfig.pluginmanager.get_plugins()
                )
                assert has_plugin == (os.environ['EXPECT_PLUGIN'] == '1')
                value = (pytestconfig._env_timeout if has_plugin
                         else pytestconfig.getoption('timeout'))
                expected = os.environ['EXPECT_TIMEOUT']
                assert value == (None if expected == 'none' else float(expected))
                watchers = [t for t in threading.enumerate()
                            if t.name.startswith('bt-test-timeout-')]
                assert bool(watchers) == (not has_plugin and bool(value))

            def test_slow():
                Path('slow-started').write_text('entered', encoding='utf-8')
                end = time.monotonic() + 5.0
                while time.monotonic() < end:
                    time.sleep(0.01)
            """),
        encoding="utf-8",
    )
    return tmp_path


def _run_suite(root, mode, test, *, environ=None, options=(), timeout=15):
    env = os.environ.copy()
    for key in (
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_TIMEOUT",
        "BT_TEST_TIMEOUT",
    ):
        env.pop(key, None)
    env.update({"PYTHON_DOTENV_DISABLED": "1", "BT_SKIP_PYTEST_TMP_CLEANUP": "1"})
    if mode in ("explicit", "disabled"):
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if environ:
        env.update(environ)
    plugin_args = ["-p", "pytest_timeout"] if mode == "explicit" else []
    command = [
        sys.executable,
        "-m",
        "pytest",
        *plugin_args,
        "-p",
        "no:cacheprovider",
        "-q",
        "-o",
        "addopts=",
        *options,
        f"test_probe.py::{test}",
    ]
    started = time.monotonic()
    result = subprocess.run(
        command, cwd=root, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    return result, time.monotonic() - started


@pytest.mark.parametrize("mode", ["autoload", "explicit", "disabled"])
def test_fast_test_uses_one_timeout_owner_and_default(isolated_suite, mode):
    env = {"EXPECT_PLUGIN": "0" if mode == "disabled" else "1", "EXPECT_TIMEOUT": "90"}
    result, _ = _run_suite(isolated_suite, mode, "test_fast", environ=env)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("mode", ["autoload", "explicit", "disabled"])
def test_explicit_timeout_interrupts_slow_test(isolated_suite, mode):
    # Limit the external plugin to the test body: optional SDK imports in
    # unrelated autouse setup must not masquerade as this negative control.
    (isolated_suite / "pytest.ini").write_text(
        "[pytest]\ntimeout_func_only = true\n", encoding="utf-8"
    )
    result, elapsed = _run_suite(isolated_suite, mode, "test_slow", options=("--timeout=0.15",))
    output = result.stdout + result.stderr
    assert result.returncode != 0, result.stdout + result.stderr
    assert (isolated_suite / "slow-started").read_text(encoding="utf-8") == "entered"
    if mode == "disabled":
        assert "TimeoutError" in output
        assert "FAILED test_probe.py::test_slow" in output
    else:
        assert "Failed: Timeout" in output or "+++ Timeout +++" in output
    for unrelated in ("conflicting option string", "ERROR collecting", "ImportError"):
        assert unrelated not in output
    assert elapsed < 8.0


@pytest.mark.parametrize(
    "mode,bt_timeout,pytest_timeout,ini,options,expected",
    [
        ("autoload", "1.7", None, "", (), "1.7"),
        ("explicit", "1.7", "2.2", "", (), "2.2"),
        ("explicit", "1.7", None, "timeout = 3.3\n", (), "3.3"),
        ("explicit", "1.7", None, "timeout = 0\n", (), "0"),
        ("explicit", "1.7", None, "timeout =\n", (), "none"),
        ("explicit", "1.7", None, "", ("-o", "timeout=5"), "5"),
        ("explicit", "1.7", None, "", ("-o", "timeout="), "none"),
        ("autoload", "1.7", "2.2", "timeout = 3.3\n", ("--timeout=4",), "4"),
        ("autoload", "1.7", "2.2", "timeout = 3.3\n", ("--timeout=0",), "0"),
        ("disabled", "1.7", None, "", (), "1.7"),
        ("disabled", "1.7", None, "", ("--timeout=4",), "4"),
    ],
)
def test_timeout_precedence_and_bt_default(
    isolated_suite, mode, bt_timeout, pytest_timeout, ini, options, expected
):
    (isolated_suite / "pytest.ini").write_text("[pytest]\n" + ini, encoding="utf-8")
    env = {
        "BT_TEST_TIMEOUT": bt_timeout,
        "EXPECT_PLUGIN": "0" if mode == "disabled" else "1",
        "EXPECT_TIMEOUT": expected,
    }
    if pytest_timeout is not None:
        env["PYTEST_TIMEOUT"] = pytest_timeout
    result, _ = _run_suite(isolated_suite, mode, "test_fast", environ=env, options=options)
    assert result.returncode == 0, result.stdout + result.stderr
