"""Isolated regressions for iteration 78 developer tools."""
import ast
import json
import os
from pathlib import Path
import sys
import subprocess

import pytest

from tools.doc_coverage_scanner import DocCoverageScanner
from tools.deep_reorganize_docs import DeepDocsReorganizer
from tools.dependency_analyzer import ClassDependencyAnalyzer
from scripts import benchmark_factor_research_pair as pair
from scripts import profile_performance as profiler


def test_document_scanner_counts_scopes_and_missing_module(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    file = root / "mixed.py"
    file.write_text('''class Public:
    async def method(self): pass
async def top():
    def nested(): pass
class Documented:
    """class docs"""
    def method(self):
        """method docs"""
def documented():
    """function docs"""
''', encoding="utf-8")
    scanner = DocCoverageScanner(str(root))
    stats = scanner.scan_file(file)
    scanner.stats = stats
    assert (stats.total_modules, stats.documented_modules) == (1, 0)
    assert (stats.total_classes, stats.documented_classes) == (2, 1)
    assert (stats.total_methods, stats.documented_methods) == (2, 1)
    assert (stats.total_functions, stats.documented_functions) == (2, 1)
    assert stats.overall_coverage == pytest.approx(50)
    report = scanner.generate_report()
    assert "Modules Missing" in report
    assert "| `source/mixed.py` | 1 | 1 | 1 | 1 | **4** |" in report


def test_translation_conflicts_preserved_and_matching_files_removed(tmp_path):
    zh = tmp_path / "source/locales/zh"
    cn = tmp_path / "source/locales/zh_CN"
    (zh / "nested").mkdir(parents=True)
    (cn / "nested").mkdir(parents=True)
    (zh / "nested/conflict.po").write_text("source")
    (cn / "nested/conflict.po").write_text("destination")
    (zh / "same.po").write_text("identical")
    (cn / "same.po").write_text("identical")
    (zh / "new.po").write_text("new")
    with pytest.raises(RuntimeError, match="conflict.po"):
        DeepDocsReorganizer(str(tmp_path)).phase6_cleanup_source()
    assert (zh / "nested/conflict.po").read_text() == "source"
    assert (cn / "nested/conflict.po").read_text() == "destination"
    assert not (zh / "same.po").exists()
    assert (cn / "new.po").read_text() == "new"
    (zh / "nested/conflict.po").unlink()
    DeepDocsReorganizer(str(tmp_path)).phase6_cleanup_source()
    assert not zh.exists()


def test_metaclass_edges_and_aliases():
    analyzer = ClassDependencyAnalyzer("sample.py")
    analyzer.visit(ast.parse('''from package import MetaParams as Alias
import other as o
class A(metaclass=Alias): pass
class B(metaclass=o.CustomMeta): pass
class C: pass
'''))
    assert analyzer.classes["A"].metaclass == "package.MetaParams"
    assert analyzer.classes["B"].metaclass == "other.CustomMeta"
    assert analyzer.classes["A"].has_metaprogramming
    assert analyzer.classes["B"].has_metaprogramming
    assert not analyzer.classes["C"].has_metaprogramming
    assert {(x.source, x.target) for x in analyzer.dependencies if x.edge_type == "metaclass"} == {
        ("A", "package.MetaParams"), ("B", "other.CustomMeta")}


def test_performance_benchmark_runs_all_and_propagates_failures(monkeypatch):
    from tools.performance_benchmark import PerformanceBenchmark
    b = PerformanceBenchmark()
    calls = []
    for name in ("strategy_creation", "indicator_calculation", "data_access", "parameter_access"):
        monkeypatch.setattr(b, "benchmark_" + name, lambda name=name: calls.append(name))
    b.run_all_benchmarks()
    assert calls == ["strategy_creation", "indicator_calculation", "data_access", "parameter_access"]
    def fail():
        raise ValueError("failed baseline")
    monkeypatch.setattr(b, "benchmark_data_access", fail)
    with pytest.raises(ValueError, match="failed baseline"):
        b.run_all_benchmarks()


def test_data_access_benchmark_uses_run_result(monkeypatch):
    from tools.performance_benchmark import PerformanceBenchmark
    b = PerformanceBenchmark()
    b.benchmark_data_access()
    assert b.results["data_access"]["data_points"] == 1000
    assert b.results["data_access"]["avg_access_time_us"] > 0


def test_thread_contention_relative_to_single_thread():
    # Import only the pure helper: the historical analyzer imports optional IB
    # dependencies and patches sys.modules at import time.
    source = Path("tools/performance_bottleneck_analyzer.py").read_text()
    tree = ast.parse(source)
    helper = next(x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == "_has_thread_contention")
    ns = {}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "helper", "exec"), ns)
    check = ns["_has_thread_contention"]
    assert not check(1, 3, 2)
    assert check(1, 3.01, 2)
    assert not check(1, 999, 1)


def test_profiler_discovers_duplicate_names_and_no_candidates(tmp_path, monkeypatch):
    for directory in ("one", "two"):
        path = tmp_path / directory / "test_01_equal.py"
        path.parent.mkdir()
        path.write_text("def test_one(): pass\n", encoding="utf-8")
    class_file = tmp_path / "test_class.py"
    class_file.write_text("class TestExample:\n    def test_method(self): pass\n")
    configs = profiler.discover_strategies(str(tmp_path))
    assert len(configs) == 3
    assert len({v[0] for v in configs.values()}) == 3
    assert any(value[1] == "TestExample::test_method" for value in configs.values())
    monkeypatch.setattr(profiler, "discover_strategies", lambda: {})
    monkeypatch.setattr(sys, "argv", ["profile_performance.py", "--list"])
    assert profiler.main() == 1


def test_profiler_uses_pytest_runner_for_fixtures_and_parametrization(tmp_path):
    target = tmp_path / "test_param.py"
    target.write_text('''import pytest
@pytest.fixture
def fixture(): return 7
@pytest.mark.parametrize("value", [1, 2])
def test_both(fixture, value): assert fixture == 7 and value in (1, 2)
''')
    # An absolute test path remains absolute when joined with PROJECT_ROOT.
    script = (
        "import sys; from scripts.profile_performance import profile_single_strategy; "
        "result = profile_single_strategy((1, sys.argv[1], 'test_both')); "
        "print(result[3]); sys.exit(result[3] != 'SUCCESS')"
    )
    conda = Path("/Users/yunjinqi/opt/anaconda3/bin/conda")
    python_command = ([str(conda), "run", "--no-capture-output", "-n", "base", "python"]
                      if conda.exists() else [sys.executable])
    result = subprocess.run(
        [*python_command, "-c", script, str(target)],
        capture_output=True, text=True, timeout=30, env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


@pytest.mark.parametrize("changed", ["asset", "calendar", "manifest", "selection", None])
def test_pair_rejects_input_changes_between_runs(tmp_path, monkeypatch, changed):
    data = tmp_path / "data"
    metadata = data / "_metadata"
    metadata.mkdir(parents=True)
    (metadata / "manifest.json").write_text(json.dumps({"output": {"symbols": [{"symbol": "S", "file": "asset.csv"}]}}))
    (metadata / "observed_calendar.csv").write_text("date\n2024-01-01\n")
    asset = data / "asset.csv"
    asset.write_text("price\n1\n")
    roots = {}
    for name in ("baseline", "candidate"):
        root = tmp_path / name
        (root / "backtrader").mkdir(parents=True)
        (root / "backtrader/__init__.py").write_text("")
        roots[name] = root
    monkeypatch.setattr(pair, "_dependency_snapshot", lambda: {})
    monkeypatch.setattr(pair, "_inspect_side", lambda root, *args, **kwargs: {
        "root": str(root), "source_revision": "synthetic", "source_hashes": {"x": "same"}, "effective_configs": {"025": {}},
        "entrypoints": {"025": {"save_mode": "factor_panel_csv", "options": {"--no-charts": True}}},
        "module_probe": {"returncode": 0, "modules": {"backtrader": str(root / "backtrader/__init__.py"), "research": str(root / "backtrader/__init__.py")}},
    })
    monkeypatch.setattr(pair, "_source_manifest", lambda root: {"x": "same"})
    def run(**kwargs):
        if changed == "asset":
            asset.write_text("price\n999\n")
        elif changed == "calendar":
            (metadata / "observed_calendar.csv").write_text("date\n2024-01-02\n")
        elif changed == "manifest":
            (metadata / "manifest.json").write_text((metadata / "manifest.json").read_text() + " ")
        elif changed == "selection":
            (data / "other.csv").write_text("price\n2\n")
            (metadata / "manifest.json").write_text(json.dumps({"output": {"symbols": [{"symbol": "T", "file": "other.csv"}]}}))
        return {"validation": {"status": "OK", "problems": []}, "kind": kwargs["kind"], "side": kwargs["side"],
                "example": kwargs["example"], "wall_s": 1.0, "cpu_tree_s": 1.0, "peak_rss_tree_bytes": 1}
    monkeypatch.setattr(pair, "_run_case", run)
    out = tmp_path / "out"
    rc = pair.main(["--baseline-root", str(roots["baseline"]), "--candidate-root", str(roots["candidate"]),
        "--data-dir", str(data), "--output", str(out), "--symbols", "1", "--groups", "3", "--example", "025"])
    payload = json.loads((out / "benchmark.json").read_text())
    if changed is None:
        assert rc == 0
        assert payload["status"] == "SMOKE_ONLY"
        assert payload["input"]["selected_run_input_unchanged"] is True
        assert len(payload["runs"]) == 8
    else:
        assert rc == 1
        assert payload["status"] != "OK"
        assert "input changed during" in payload["error"]
        assert payload["input"]["selected_run_input_unchanged"] is False


def test_contention_analyzer_uses_repeatable_single_thread_baseline():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    import threading
    source = Path("tools/performance_bottleneck_analyzer.py").read_text()
    tree = ast.parse(source)
    cls = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == "PerformanceBottleneckAnalyzer")
    method = next(x for x in cls.body if isinstance(x, ast.FunctionDef) and x.name == "analyze_thread_contention")
    helper = next(x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == "_has_thread_contention")
    times = iter([value for elapsed in [1] * 3 + [2] * 3 + [10] * 3 + [10] * 3 + [20] * 3 for value in (0, elapsed)])
    class Thread:
        def __init__(self, target): pass
        def start(self): pass
        def join(self): pass
    ns = {"threading": SimpleNamespace(Thread=Thread, Lock=threading.Lock),
          "time": SimpleNamespace(perf_counter=lambda: next(times)),
          "patch": lambda *args: nullcontext(Mock()), "Mock": Mock}
    exec(compile(ast.Module(body=[helper, method], type_ignores=[]), "analyzer", "exec"), ns)
    subject = SimpleNamespace(reset_environment=lambda: None, profile_execution=lambda label: nullcontext(), bottlenecks=[])
    ns["analyze_thread_contention"](subject)
    assert [item["operation"] for item in subject.bottlenecks] == ["threads_5"]
    assert subject.bottlenecks[0]["baseline"] == 1


@pytest.mark.parametrize("fail", [False, True])
def test_contention_threads_share_stub_and_propagate_errors(fail):
    import threading
    import time
    from contextlib import contextmanager, nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    source = Path("tools/performance_bottleneck_analyzer.py").read_text()
    tree = ast.parse(source)
    cls = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == "PerformanceBottleneckAnalyzer")
    method = next(x for x in cls.body if isinstance(x, ast.FunctionDef) and x.name == "analyze_thread_contention")
    helper = next(x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == "_has_thread_contention")
    patch_events = []
    calls = []
    @contextmanager
    def shared_patch(name):
        patch_events.append(("enter", name))
        try:
            yield Mock()
        finally:
            patch_events.append(("exit", name))
    def store():
        calls.append(1)
        if fail:
            raise ValueError("store unavailable")
    ns = {"threading": threading, "time": time, "patch": shared_patch, "Mock": Mock, "IBStore": store}
    exec(compile(ast.Module(body=[helper, method], type_ignores=[]), "analyzer", "exec"), ns)
    subject = SimpleNamespace(reset_environment=lambda: None, profile_execution=lambda label: nullcontext(), bottlenecks=[])
    if fail:
        with pytest.raises(RuntimeError, match="concurrent store access failed") as exc:
            ns["analyze_thread_contention"](subject)
        assert isinstance(exc.value.__cause__, ValueError)
        assert subject.bottlenecks == []
    else:
        ns["analyze_thread_contention"](subject)
        assert len(calls) == (1 + 2 + 5 + 10 + 20) * 3
    assert [event[0] for event in patch_events] == ["enter", "exit"]
