"""
Pytest configuration file for Backtrader tests.

Handles:
1. Cleanup of temp directories to avoid permission issues on Windows.
2. Optional switch to make `import backtrader` resolve to the installed
   site-packages copy instead of the local repository copy.

Default behaviour
-----------------
Running ``pytest`` from the repository root resolves ``import backtrader``
to the local repository's ``backtrader/`` directory (because Python places
the cwd at the front of ``sys.path``). This is what you want during
development.

Forcing the installed copy
--------------------------
Sometimes you want to run the test suite against the installed package
(for example, smoke-testing a wheel that was just installed). Either:

- Set the environment variable ``BACKTRADER_USE_INSTALLED=1``, or
- Pass ``--use-installed-backtrader`` on the pytest command line.

When activated, the local ``backtrader/`` directory is removed from
``sys.path`` BEFORE pytest collects any test, so the first ``import
backtrader`` resolves to ``site-packages/backtrader``.

Note: in either case, the test code itself does not change. The active
package is reported once at session start so you can confirm the source.
"""

from __future__ import annotations

import ctypes
import glob
import os

import pytest
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
_LOCAL_BACKTRADER = _REPO_ROOT / "backtrader"


def _ensure_local_sdk_on_path() -> None:
    """Place the local bt_api_py checkout and its subpackages ahead of site-packages."""
    candidates = [
        Path("D:/bt_api_py"),
        _REPO_ROOT.parent / "bt_api_py",
    ]
    sdk_root = next(
        (p.resolve() for p in candidates if (p / "bt_api_py").is_dir() and (p / "bt_api").is_dir()),
        None,
    )
    if sdk_root is None:
        return
    sub_srcs = sorted((sdk_root / "bt_api").glob("bt_api_*/src")) if (sdk_root / "bt_api").is_dir() else []
    desired = [str(sdk_root)] + [str(p.resolve()) for p in sub_srcs]
    for entry in reversed(desired):
        if entry in sys.path:
            sys.path.remove(entry)
        sys.path.insert(0, entry)
    for name in list(sys.modules):
        if name == "bt_api_py" or name.startswith("bt_api_"):
            mod = sys.modules.get(name)
            mod_file = getattr(mod, "__file__", None) or ""
            if mod_file and not mod_file.lower().startswith(str(sdk_root).lower()):
                sys.modules.pop(name, None)


if os.environ.get("BACKTRADER_USE_INSTALLED", "").strip() not in {"1", "true", "TRUE", "yes"}:
    _ensure_local_sdk_on_path()


def remove_readonly(func, path, excinfo):
    """Error handler for shutil.rmtree to handle read-only files on Windows."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def _should_use_installed(config) -> bool:
    """Return True if the user asked us to resolve backtrader from site-packages."""
    if os.environ.get("BACKTRADER_USE_INSTALLED", "").strip() in {"1", "true", "TRUE", "yes"}:
        return True
    return bool(getattr(config.option, "use_installed_backtrader", False))


def _strip_local_backtrader_from_path() -> list[str]:
    """Remove every sys.path entry that would shadow the installed backtrader.

    Returns the list of paths that were removed (for diagnostic logging).
    """
    repo_root_str = str(_REPO_ROOT)
    removed: list[str] = []
    new_path = []
    for entry in sys.path:
        # Treat the empty string as "current directory" — pytest inserts it
        # when invoked from the repo root.
        normalized = os.path.realpath(entry) if entry else os.path.realpath(os.getcwd())
        if normalized == os.path.realpath(repo_root_str):
            removed.append(entry)
            continue
        new_path.append(entry)
    sys.path[:] = new_path

    # Also evict any half-imported repo-local backtrader from sys.modules so
    # the next ``import backtrader`` performs a fresh resolution.
    for name in list(sys.modules):
        module = sys.modules.get(name)
        if module is None:
            continue
        module_file = getattr(module, "__file__", None) or ""
        if module_file.startswith(str(_LOCAL_BACKTRADER)):
            sys.modules.pop(name, None)
    return removed


def _has_pytest_timeout(pluginmanager) -> bool:
    """Find the actual plugin module regardless of its registration name."""
    return any(
        getattr(plugin, "__name__", None) == "pytest_timeout"
        for plugin in pluginmanager.get_plugins()
    )


def pytest_addoption(parser, pluginmanager):
    parser.addoption(
        "--use-installed-backtrader",
        action="store_true",
        default=False,
        help="Resolve `import backtrader` against the installed site-packages "
        "copy instead of the local repository copy. Equivalent to "
        "BACKTRADER_USE_INSTALLED=1.",
    )
    if not _has_pytest_timeout(pluginmanager):
        parser.addoption(
            "--timeout",
            action="store",
            type=float,
            default=float(os.environ.get("BT_TEST_TIMEOUT", "90")),
            help="Per-test timeout in seconds (0 to disable; default: 90s).",
        )


# Heavy strategy regression tests dominate suite wall-time (measured ~94% of
# total CPU on 2026-05-30). Rather than tag the *entire* subtree as slow, we
# split it by measured per-file duration: only the fastest ~35% (by count)
# stay in the fast tier, while the slowest ~65% are tagged ``slow`` so a fast
# dev loop can skip them with ``-m "not slow"``. The faster tier still runs on
# every ``make test-fast`` so refactors get real strategy coverage. The split
# is data-driven from a committed durations file and applied dynamically at
# collection time, so NO test source is edited and regenerated/new tests keep
# working (unknown files default to the fast tier). See
# docs/SLOW_TESTS_TODO.md (TODO-9).
_STRATEGIES_REL = os.path.join("tests", "functional", "strategies")
_DURATIONS_FILE = _REPO_ROOT / _STRATEGIES_REL / ".test_durations.json"


def _load_slow_threshold():
    """Return (durations_by_relpath, threshold_seconds) for strategy tests.

    A strategy test file whose recorded duration is >= threshold is treated as
    ``slow``. The threshold is the Nth-percentile duration of recorded
    strategy-test durations, where N defaults to 35 (i.e. only the fastest
    ~35% stay in the fast tier and the slowest ~65% are tagged slow) and can be
    overridden with the ``BT_SLOW_PERCENTILE`` environment variable (e.g.
    ``BT_SLOW_PERCENTILE=50`` keeps the fastest ~50% in the fast loop).

    Returns (None, None) when the durations file is missing/unreadable so the
    caller can fall back to tagging the whole subtree.
    """
    import json

    try:
        with open(_DURATIONS_FILE, encoding="utf-8") as fh:
            durations = json.load(fh)
    except (OSError, ValueError):
        return None, None
    if not isinstance(durations, dict) or not durations:
        return None, None

    try:
        pct = float(os.environ.get("BT_SLOW_PERCENTILE", "35"))
    except ValueError:
        pct = 35.0
    pct = min(max(pct, 0.0), 100.0)

    values = sorted(float(v) for v in durations.values())
    # Linear-interpolated percentile (numpy-free).
    if len(values) == 1:
        threshold = values[0]
    else:
        rank = (pct / 100.0) * (len(values) - 1)
        lo = int(rank)
        hi = min(lo + 1, len(values) - 1)
        frac = rank - lo
        threshold = values[lo] + (values[hi] - values[lo]) * frac
    # Normalize keys to forward-slash relative paths for robust matching.
    norm = {str(k).replace("\\", "/"): float(v) for k, v in durations.items()}
    return norm, threshold


def pytest_collection_modifyitems(config, items):
    """Apply dynamic slow markers and isolate wall-clock microbenchmarks.

    No test source is modified; the marker is applied dynamically based on the
    test's file path and its recorded duration. Run ``pytest -m "not slow"``
    (or ``make test-fast``) for a fast development loop that still exercises
    the faster half of the strategy suite. Run the full ``pytest`` (or
    ``make test-all``) for complete regression coverage.

    Tests marked ``performance`` use short wall-clock measurements or
    time-bounded latency contracts. They are skipped under xdist or coverage
    tracing because either environment makes the measurements non-deterministic.
    ``make test-performance`` runs them in the required serial lane, and
    ``make test-all`` invokes that lane after its parallel functional suite.
    """
    import pytest

    xdist_workers = getattr(config.option, "numprocesses", None)
    xdist_active = hasattr(config, "workerinput") or xdist_workers not in (None, 0, "0")
    coverage_active = bool(os.environ.get("COV_CORE_SOURCE"))
    if xdist_active or coverage_active:
        if xdist_active:
            reason = "CPU-contended wall-clock test; run `make test-performance` without xdist"
        else:
            reason = "coverage tracing makes wall-clock test timing unreliable"
        skip_performance = pytest.mark.skip(reason=reason)
        for item in items:
            if item.get_closest_marker("performance") is not None:
                item.add_marker(skip_performance)

    repo_root = str(_REPO_ROOT)
    durations, threshold = _load_slow_threshold()

    for item in items:
        try:
            rel = os.path.relpath(str(item.fspath), repo_root).replace("\\", "/")
        except Exception:
            continue
        if not rel.startswith(_STRATEGIES_REL.replace("\\", "/")):
            continue
        if durations is None:
            # No durations data: conservatively tag the whole subtree slow.
            item.add_marker(pytest.mark.slow)
            continue
        recorded = durations.get(rel)
        # Unknown/new files default to the FAST tier so newly added or
        # regenerated tests still run on every test-fast (and surface bugs).
        if recorded is not None and recorded >= threshold:
            item.add_marker(pytest.mark.slow)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Clean up old pytest temp directories and optionally pin backtrader resolution.

    IMPORTANT: Skip cleanup when running as an xdist worker to avoid deleting
    temp directories that other workers or the controller are actively using.
    """
    if _has_pytest_timeout(config.pluginmanager):
        # pytest-timeout resolves CLI > PYTEST_TIMEOUT > ini. Preserve all
        # three (including explicitly empty values) before supplying our
        # historical fallback. This hook must run before its pytest_configure.
        overridden_ini = getattr(config, "_override_ini", ()) or ()
        explicit_ini = "timeout" in config.inicfg or any(
            item.partition("=")[0].strip() == "timeout" for item in overridden_ini
        )
        if (
            config.getoption("timeout") is None
            and "PYTEST_TIMEOUT" not in os.environ
            and not explicit_ini
        ):
            config.option.timeout = float(os.environ.get("BT_TEST_TIMEOUT", "90"))

    if _should_use_installed(config):
        removed = _strip_local_backtrader_from_path()
        # Confirm the resolution by importing once now and recording the path
        # for later display once the terminal reporter is ready.
        try:
            import importlib

            backtrader = importlib.import_module("backtrader")
            origin = getattr(backtrader, "__file__", "<unknown>")
        except Exception as exc:  # pragma: no cover - diagnostic only
            origin = f"<failed: {exc!r}>"
        config._backtrader_resolution_msg = (
            f"[backtrader] forced installed copy. removed paths={removed!r} "
            f"resolved __file__={origin}"
        )

    # Skip cleanup on xdist workers, or when the caller explicitly opts out.
    if hasattr(config, "workerinput") or os.environ.get("BT_SKIP_PYTEST_TMP_CLEANUP") == "1":
        return

    root_dir = str(_REPO_ROOT)
    for pattern in [".pytest_tmp_*", ".pytest_tmp"]:
        for path in glob.glob(os.path.join(root_dir, pattern)):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, onerror=remove_readonly)
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _per_test_timeout_watchdog(request):
    """Fail any test that runs longer than --timeout seconds (default 90s)."""
    if _has_pytest_timeout(request.config.pluginmanager):
        # The selected external plugin exclusively owns interruption.
        yield
        return
    timeout_s = getattr(request.config.option, "timeout", None)
    if timeout_s is None:
        try:
            timeout_s = float(os.environ.get("BT_TEST_TIMEOUT", "90"))
        except ValueError:
            timeout_s = 90.0
    if not timeout_s or timeout_s <= 0:
        yield
        return

    target_tid = threading.get_ident()
    done_event = threading.Event()
    spawned_popens: list[subprocess.Popen] = []
    orig_popen_init = subprocess.Popen.__init__

    def _tracked_popen_init(self, *args, **kwargs):
        orig_popen_init(self, *args, **kwargs)
        spawned_popens.append(self)

    subprocess.Popen.__init__ = _tracked_popen_init  # type: ignore[method-assign]

    def _inject_async_timeout():
        exc_type = ctypes.py_object(TimeoutError)
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(target_tid),
            exc_type,
        )

    def _watchdog():
        if done_event.wait(timeout_s):
            return
        for proc in list(spawned_popens):
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        while not done_event.is_set():
            _inject_async_timeout()
            if done_event.wait(0.2):
                break

    watcher = threading.Thread(
        target=_watchdog,
        name=f"bt-test-timeout-{request.node.name}",
        daemon=True,
    )
    watcher.start()
    try:
        yield
    finally:
        done_event.set()
        subprocess.Popen.__init__ = orig_popen_init  # type: ignore[method-assign]
        # Clear any pending async exception if it raced with normal completion.
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(target_tid),
            None,
        )


@pytest.fixture(autouse=True)
def _configure_execution_journal_ports():
    """Register Backtrader's typed journal ports for journals built inside a test.

    ``bt_api_execution.journal`` now takes typed, versioned port instances
    instead of whole modules, and a journal captures the process-registered set
    at construction time, so the registration must exist before the test opens
    one.  The same port instances are re-registered every test (the SDK treats a
    repeated identical instance as a no-op) and the slot is cleared again on the
    way out so no suite leaks its registration into the next one.
    """
    try:
        from bt_api_execution.journal import reset_journal_ports

        from backtrader.execution._journal_ports import install_backtrader_journal_ports
    except ImportError:
        yield
        return
    install_backtrader_journal_ports()
    try:
        yield
    finally:
        reset_journal_ports()


def pytest_report_header(config):
    """Show which backtrader copy is being used at session start."""
    msg = getattr(config, "_backtrader_resolution_msg", None)
    if msg:
        return msg
    try:
        import backtrader

        return f"backtrader: {getattr(backtrader, '__file__', '<unknown>')}"
    except Exception:
        return None
