"""Exercise explicitly supplied release candidates in fresh offline venvs.

The wheelhouse must already contain public dependency wheels. No index, local
editable installation, host site-packages, or network trading is used. Output
is evidence for the supplied files only; it does not assert their publication.
"""

import argparse
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import venv
import zipfile


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "source-root",
        "wheelhouse",
        "bt-wheel",
        "bt-sdist",
        "sdk-wheel",
        "base-wheel",
        "runtime-wheel",
        "contracts-wheel",
        "ctp-wheel",
        "output-dir",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--version", required=True)
    return parser.parse_args()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(command, *, cwd, env, log):
    result = subprocess.run(
        command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    log.write_text(result.stdout + f"\n[exit_code={result.returncode}]\n", encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}), see {log}")


def create_environment(path):
    venv.EnvBuilder(with_pip=True, system_site_packages=False).create(path)
    return path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def verify_installed_payload(wheel, site):
    """Compare installed non-metadata payload bytes to the supplied wheel."""
    checked = {}
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise RuntimeError(f"duplicate wheel member: {wheel}")
        for member in archive.infolist():
            name = member.filename
            if member.is_dir():
                continue
            parts = name.split("/")
            if any(part in ("", ".", "..") or "\\" in part for part in parts) or parts[0].endswith(
                ".data"
            ):
                raise RuntimeError(f"unsupported wheel member: {name}")
            if parts[0].endswith(".dist-info"):
                continue
            target = (site / name).resolve()
            if not target.is_relative_to(site.resolve()) or not target.is_file():
                raise RuntimeError(f"installed member missing: {name}")
            payload = archive.read(member)
            if target.read_bytes() != payload:
                raise RuntimeError(f"installed member mismatch: {name}")
            checked[name] = hashlib.sha256(payload).hexdigest()
    if not checked:
        raise RuntimeError(f"wheel contains no payload: {wheel}")
    return checked


def requirements_from_wheel(wheel):
    with zipfile.ZipFile(wheel) as archive:
        metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise RuntimeError(f"expected one METADATA in {wheel}")
        return sorted(
            BytesParser().parsebytes(archive.read(metadata[0])).get_all("Requires-Dist", [])
        )


CORE_PROBE = r"""
import importlib.util
from pathlib import Path
import sys
import backtrader
root = Path(sys.prefix).resolve()
assert Path(backtrader.__file__).resolve().is_relative_to(root)
for name in ("bt_api_py", "bt_api_base", "bt_api_runtime", "bt_api_run_contracts"):
    assert importlib.util.find_spec(name) is None, name
from backtrader.stores.direct_btapi_store import DirectBtApiStore
from backtrader.stores.btapistore.gateway_config import start_gateway_store
for attempt in (
    lambda: DirectBtApiStore.start(object()),
    lambda: start_gateway_store(object(), data=None, broker=None, error_type=RuntimeError),
):
    try:
        attempt()
    except ImportError as exc:
        assert "strategy_state_runtime_unavailable" in str(exc), str(exc)
    else:
        raise AssertionError("live startup accepted missing runtime")
print("core import and missing-runtime preflight: PASS")
"""

LIVE_PROBE = r"""
from pathlib import Path
import importlib
import importlib.util
import sys
root = Path(sys.prefix).resolve()
for name in ("backtrader", "bt_api_py", "bt_api_base", "bt_api_runtime", "bt_api_run_contracts"):
    module = importlib.import_module(name)
    assert Path(module.__file__).resolve().is_relative_to(root), (name, module.__file__)
from backtrader.brokers.btapi_state import _require_runtime_state
assert _require_runtime_state().STATE_API_VERSION == 1
assert importlib.util.find_spec("bt_api_ctp") is None
from backtrader.stores.direct_btapi_store import DirectBtApiStore
from backtrader.stores.btapistore import _store_lifecycle
store = DirectBtApiStore(config={"exchange_kwargs": {"CTP___FUTURE": {}}})
calls = []
_store_lifecycle.start = lambda *args, **kwargs: calls.append(args) or "fake-start"
assert store.start() == "fake-start" and len(calls) == 1
print("matched installed modules and state contract without provider: PASS")
"""

CTP_PROBE = r"""
from pathlib import Path
import sys
import bt_api_ctp
assert Path(bt_api_ctp.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
from bt_api_py.trading_calendar_direct_range import TradingCalendarDirectRange, query_direct_range
from bt_api_py.service_recovery import ServiceRecoveryFlowPort
assert callable(query_direct_range)
assert TradingCalendarDirectRange is not None and ServiceRecoveryFlowPort is not None
result = query_direct_range(None, route=None, venue=None, kind=None, product=None,
                            contract=None, start_utc=None, end_utc=None, closure=None, policy=None)
assert result.status == "UNKNOWN" and result.reason == "INVALID_QUERY_SCOPE"
print("explicit CTP calendar and recovery contracts: PASS")
"""


def main():
    args = parse_args()
    source = args.source_root.resolve(strict=True)
    wheelhouse = args.wheelhouse.resolve(strict=True)
    wheels = [
        args.bt_wheel,
        args.sdk_wheel,
        args.base_wheel,
        args.runtime_wheel,
        args.contracts_wheel,
        args.ctp_wheel,
    ]
    wheels = [path.resolve(strict=True) for path in wheels]
    sdist = args.bt_sdist.resolve(strict=True)
    output = args.output_dir.resolve()
    # Never remove or reuse an existing user's directory or prior evidence.
    output.mkdir(parents=True, exist_ok=False)
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("PIP_") or key in (
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONOPTIMIZE",
            "VIRTUAL_ENV",
        ):
            env.pop(key, None)
    env.update(
        PIP_CONFIG_FILE=os.devnull,
        PIP_NO_INDEX="1",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PYTHONNOUSERSITE="1",
    )
    result = {
        "status": "IN_PROGRESS",
        "python": sys.version,
        "platform": platform.platform(),
        "source_root": str(source),
        "wheelhouse": str(wheelhouse),
        "inputs": {str(path): sha256(path) for path in (*wheels, sdist)},
        "wheelhouse_hashes": {p.name: sha256(p) for p in sorted(wheelhouse.glob("*.whl"))},
    }
    report = output / "result.json"
    report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    try:
        core_python = create_environment(output / "core")
        live_python = create_environment(output / "live")
        rebuilt_python = create_environment(output / "sdist-consumer")
        for name, interpreter in (
            ("core", core_python),
            ("live", live_python),
            ("sdist", rebuilt_python),
        ):
            result[name + "_interpreter"] = str(interpreter)
        common = [
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-cache-dir",
            "--only-binary=:all:",
            "--find-links",
            str(wheelhouse),
        ]
        run(
            [str(core_python), *common, str(wheels[0])],
            cwd=output,
            env=env,
            log=output / "core-install.log",
        )
        run(
            [str(core_python), "-m", "pip", "check"],
            cwd=output,
            env=env,
            log=output / "core-pip-check.log",
        )
        run(
            [str(core_python), "-c", CORE_PROBE], cwd=output, env=env, log=output / "core-probe.log"
        )
        verifier = source / "scripts/ci/verify_release_wheel.py"

        def verify(interpreter, wheel, label):
            install = interpreter.parent.parent / (
                "Lib/site-packages"
                if os.name == "nt"
                else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
            )
            run(
                [
                    str(interpreter),
                    str(verifier),
                    "--wheel",
                    str(wheel),
                    "--source-root",
                    str(source),
                    "--install-root",
                    str(install),
                    "--version",
                    args.version,
                    "--output",
                    str(output / (label + ".json")),
                ],
                cwd=output,
                env=env,
                log=output / (label + ".log"),
            )

        verify(core_python, wheels[0], "core-wheel")
        # Runtime is deliberately not passed as a direct install argument:
        # the live extra itself must resolve it from the wheelhouse. Its bytes
        # are compared with the explicitly supplied candidate below.
        run(
            [
                str(live_python),
                *common,
                str(wheels[0]) + "[live]",
                str(wheels[1]),
                str(wheels[2]),
                str(wheels[4]),
            ],
            cwd=output,
            env=env,
            log=output / "live-install.log",
        )
        run(
            [str(live_python), "-m", "pip", "check"],
            cwd=output,
            env=env,
            log=output / "live-pip-check.log",
        )
        run(
            [str(live_python), "-c", LIVE_PROBE], cwd=output, env=env, log=output / "live-probe.log"
        )
        run(
            [str(live_python), *common, str(wheels[5])],
            cwd=output,
            env=env,
            log=output / "ctp-install.log",
        )
        run(
            [str(live_python), "-m", "pip", "check"],
            cwd=output,
            env=env,
            log=output / "ctp-pip-check.log",
        )
        run([str(live_python), "-c", CTP_PROBE], cwd=output, env=env, log=output / "ctp-probe.log")
        live_site = live_python.parent.parent / (
            "Lib/site-packages"
            if os.name == "nt"
            else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        )
        payload_hashes = {
            path.name: verify_installed_payload(path, live_site) for path in wheels[1:]
        }
        (output / "live-payload-hashes.json").write_text(
            json.dumps(payload_hashes, indent=2), encoding="utf-8"
        )
        run(
            [str(live_python), "-m", "pip", "freeze"],
            cwd=output,
            env=env,
            log=output / "live-freeze.log",
        )
        rebuilt_dir = output / "rebuilt"
        rebuilt_dir.mkdir()
        run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-index",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(rebuilt_dir),
                str(sdist),
            ],
            cwd=output,
            env=env,
            log=output / "sdist-build.log",
        )
        rebuilt = list(rebuilt_dir.glob("*.whl"))
        if len(rebuilt) != 1:
            raise RuntimeError("sdist did not produce exactly one wheel")
        if requirements_from_wheel(rebuilt[0]) != requirements_from_wheel(wheels[0]):
            raise RuntimeError("sdist and wheel dependency declarations differ")
        result["rebuilt_wheel"] = {str(rebuilt[0]): sha256(rebuilt[0])}
        run(
            [str(rebuilt_python), *common, str(rebuilt[0])],
            cwd=output,
            env=env,
            log=output / "sdist-install.log",
        )
        run(
            [str(rebuilt_python), "-m", "pip", "check"],
            cwd=output,
            env=env,
            log=output / "sdist-pip-check.log",
        )
        run(
            [str(rebuilt_python), "-c", CORE_PROBE],
            cwd=output,
            env=env,
            log=output / "sdist-probe.log",
        )
        verify(rebuilt_python, rebuilt[0], "sdist-wheel")
        if any(sha256(path) != result["inputs"][str(path)] for path in (*wheels, sdist)):
            raise RuntimeError("candidate artifact changed during verification")
        if {p.name: sha256(p) for p in sorted(wheelhouse.glob("*.whl"))} != result[
            "wheelhouse_hashes"
        ]:
            raise RuntimeError("wheelhouse changed during verification")
        result["status"] = "PASS_LOCAL_CHECKS_ONLY"
    except Exception as exc:
        result["status"] = "FAIL"
        result["error"] = str(exc)
        raise
    finally:
        report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
