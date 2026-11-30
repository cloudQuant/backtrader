#!/usr/bin/env bash
# Build immutable local archive candidates and run offline consumer probes.
# Usage: build_release_candidate_local.sh BT_COMMIT WHEELHOUSE NEW_OUTPUT_DIR
# This script never publishes or contacts an account. Wheelhouse must already
# contain the necessary public binary dependencies for this Python/platform.
set -euo pipefail

if [ "$#" -ne 3 ]; then
    echo "Usage: $0 BT_COMMIT WHEELHOUSE NEW_OUTPUT_DIR" >&2
    exit 2
fi
BT_CANDIDATE_REF=$1
BT_INPUT_WHEELHOUSE=$2
BT_OUTPUT_DIR=$3
BT_REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
BT_REPOSITORIES_ROOT=${BT_REPOSITORIES_ROOT:-$(cd "$BT_REPO_ROOT/.." && pwd)}
BT_CONDA_BIN=${BT_CONDA_BIN:-/Users/yunjinqi/opt/anaconda3/bin/conda}
BT_SDK_COMMIT=cbc26db33bd8455687e5bbedbff4a286d6a03b04
BT_BASE_COMMIT=c350f9f7f0e09e78a0d3b1a1b88d119a4552529e
BT_RUNTIME_COMMIT=300ac385f942ac3512a4ee9fb1645e4426843416
BT_CONTRACTS_COMMIT=cb147ee98c098352b40bcfa5fdce7ddf66102f57
BT_CTP_COMMIT=86d3fcdc4b132b52b8d167c0cee01fec025381d8
BT_OKX_COMMIT=6670a600fa4cfcd8e9c49c3e0d955e581160280d
BT_BINANCE_COMMIT=e34b22e21e3e37502f87240aa203c1685efacdd6

[[ "$BT_CANDIDATE_REF" =~ ^[0-9a-f]{40}$ ]] || {
    echo 'BT_COMMIT must be a full lowercase frozen commit SHA' >&2
    exit 2
}
[ -d "$BT_INPUT_WHEELHOUSE" ] || { echo 'wheelhouse does not exist' >&2; exit 1; }
# Never overwrite or clean an existing user's directory/evidence.
mkdir "$BT_OUTPUT_DIR"
BT_OUTPUT_DIR=$(cd "$BT_OUTPUT_DIR" && pwd)
BT_INPUT_WHEELHOUSE=$(cd "$BT_INPUT_WHEELHOUSE" && pwd)
mkdir "$BT_OUTPUT_DIR/sources" "$BT_OUTPUT_DIR/wheels" "$BT_OUTPUT_DIR/logs"
unset PYTHONPATH PYTHONHOME PYTHONOPTIMIZE VIRTUAL_ENV
export PYTHONNOUSERSITE=1 PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1

archive_commit() {
    local name=$1 repository=$2 reference=$3 commit
    commit=$(git -C "$repository" rev-parse --verify "${reference}^{commit}")
    mkdir "$BT_OUTPUT_DIR/sources/$name"
    git -C "$repository" archive "$commit" | tar -xf - -C "$BT_OUTPUT_DIR/sources/$name"
    printf '%s %s\n' "$name" "$commit" >> "$BT_OUTPUT_DIR/commits.txt"
}
archive_commit backtrader "$BT_REPO_ROOT" "$BT_CANDIDATE_REF"
archive_commit sdk "$BT_REPOSITORIES_ROOT/bt_api_py" "$BT_SDK_COMMIT"
archive_commit base "$BT_REPOSITORIES_ROOT/bt_api_base" "$BT_BASE_COMMIT"
archive_commit runtime "$BT_REPOSITORIES_ROOT/bt_api_runtime" "$BT_RUNTIME_COMMIT"
archive_commit contracts "$BT_REPOSITORIES_ROOT/bt_api_run_contracts" "$BT_CONTRACTS_COMMIT"
archive_commit ctp "$BT_REPOSITORIES_ROOT/bt_api_ctp" "$BT_CTP_COMMIT"
archive_commit okx "$BT_REPOSITORIES_ROOT/bt_api_okx" "$BT_OKX_COMMIT"
archive_commit binance "$BT_REPOSITORIES_ROOT/bt_api_binance" "$BT_BINANCE_COMMIT"

"$BT_CONDA_BIN" run --no-capture-output -n base python -c '
import json, platform, sys
from importlib.metadata import version
print(json.dumps({"python": sys.version, "executable": sys.executable,
                  "platform": platform.platform(),
                  "tools": {name: version(name) for name in ("build", "setuptools", "wheel", "pip", "packaging")}}, indent=2))
' > "$BT_OUTPUT_DIR/toolchain.json"

for entry in sdk:sdk base:base contracts:contracts runtime:runtime/runtime ctp:ctp okx:okx binance:binance; do
    name=${entry%%:*}
    source=${entry#*:}
    "$BT_CONDA_BIN" run --no-capture-output -n base python -m build --wheel --no-isolation \
        --outdir "$BT_OUTPUT_DIR/wheels" "$BT_OUTPUT_DIR/sources/$source" \
        > "$BT_OUTPUT_DIR/logs/$name-build.log" 2>&1
done
"$BT_CONDA_BIN" run --no-capture-output -n base python -m build --no-isolation \
    --outdir "$BT_OUTPUT_DIR/wheels" "$BT_OUTPUT_DIR/sources/backtrader" \
    > "$BT_OUTPUT_DIR/logs/backtrader-build.log" 2>&1

# Copy the caller's offline dependencies to an isolated, hashed wheelhouse. Do
# not allow an older same-version local project wheel to replace this build.
"$BT_CONDA_BIN" run --no-capture-output -n base python - "$BT_INPUT_WHEELHOUSE" "$BT_OUTPUT_DIR" <<'PY'
import hashlib, json, shutil, sys
from pathlib import Path
source, output = map(Path, sys.argv[1:])
stage = output / "wheelhouse"
stage.mkdir()
own = {"back-trader-python", "bt-api-py", "bt-api-base", "bt-api-runtime", "bt-api-run-contracts", "bt-api-ctp", "bt-api-okx", "bt-api-binance"}
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
def wheel_distribution(path):
    return path.name.split("-", 1)[0].lower().replace("_", "-")
original = sorted(source.glob("*.whl"))
if not original:
    raise RuntimeError("wheelhouse contains no wheels")
for path in original:
    if wheel_distribution(path) not in own:
        shutil.copyfile(path, stage / path.name)
for path in sorted((output / "wheels").glob("*.whl")):
    shutil.copyfile(path, stage / path.name)
manifest = {
    "input_wheelhouse": str(source),
    "input_wheelhouse_hashes": {p.name: digest(p) for p in original},
    "staged_wheelhouse_hashes": {p.name: digest(p) for p in sorted(stage.glob("*.whl"))},
    "built_artifact_hashes": {p.name: digest(p) for p in sorted((output / "wheels").iterdir())},
}
(output / "artifact-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

shopt -s nullglob
bt_wheels=("$BT_OUTPUT_DIR"/wheels/back_trader_python-*.whl)
bt_sdists=("$BT_OUTPUT_DIR"/wheels/back_trader_python-*.tar.gz)
sdk_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_py-*.whl)
base_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_base-*.whl)
runtime_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_runtime-*.whl)
contracts_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_run_contracts-*.whl)
ctp_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_ctp-*.whl)
okx_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_okx-*.whl)
binance_wheels=("$BT_OUTPUT_DIR"/wheels/bt_api_binance-*.whl)
for count in "${#bt_wheels[@]}" "${#bt_sdists[@]}" "${#sdk_wheels[@]}" "${#base_wheels[@]}" "${#runtime_wheels[@]}" "${#contracts_wheels[@]}" "${#ctp_wheels[@]}" "${#okx_wheels[@]}" "${#binance_wheels[@]}"; do
    [ "$count" -eq 1 ] || { echo 'expected exactly one artifact per project' >&2; exit 1; }
done
bt_version=$("$BT_CONDA_BIN" run --no-capture-output -n base python -c 'import runpy, sys; print(runpy.run_path(sys.argv[1])["__version__"])' "$BT_OUTPUT_DIR/sources/backtrader/backtrader/version.py")
"$BT_CONDA_BIN" run --no-capture-output -n base python "$BT_OUTPUT_DIR/sources/backtrader/scripts/ci/verify_release_combination.py" \
    --source-root "$BT_OUTPUT_DIR/sources/backtrader" --wheelhouse "$BT_OUTPUT_DIR/wheelhouse" \
    --bt-wheel "${bt_wheels[0]}" --bt-sdist "${bt_sdists[0]}" --sdk-wheel "${sdk_wheels[0]}" \
    --base-wheel "${base_wheels[0]}" --runtime-wheel "${runtime_wheels[0]}" --contracts-wheel "${contracts_wheels[0]}" \
    --ctp-wheel "${ctp_wheels[0]}" --output-dir "$BT_OUTPUT_DIR/consumer" --version "$bt_version" \
    > "$BT_OUTPUT_DIR/logs/consumer.log" 2>&1

# Verify exact local candidate provider wheels in a separate target over the
# clean installed live venv; this does not change the original live venv.
BT_LIVE_PYTHON="$BT_OUTPUT_DIR/consumer/live/bin/python"
BT_PROVIDER_TARGET="$BT_OUTPUT_DIR/provider-target"
"$BT_LIVE_PYTHON" -m pip install --no-index --no-deps --no-cache-dir --target "$BT_PROVIDER_TARGET" \
    "${okx_wheels[0]}" "${binance_wheels[0]}" > "$BT_OUTPUT_DIR/logs/provider-install.log" 2>&1
PYTHONPATH="$BT_PROVIDER_TARGET" "$BT_LIVE_PYTHON" -m pip check > "$BT_OUTPUT_DIR/logs/provider-pip-check.log" 2>&1
(cd "$BT_OUTPUT_DIR" && PYTHONPATH="$BT_PROVIDER_TARGET" "$BT_LIVE_PYTHON" \
    "$BT_OUTPUT_DIR/sources/backtrader/scripts/ci/verify_release_providers.py" --mode candidate \
    > "$BT_OUTPUT_DIR/logs/provider-candidate.log" 2>&1)
"$BT_CONDA_BIN" run --no-capture-output -n base python - "$BT_OUTPUT_DIR" <<'PY'
import hashlib, json, sys
from pathlib import Path
output = Path(sys.argv[1])
manifest = json.loads((output / "artifact-manifest.json").read_text(encoding="utf-8"))
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
for directory, key in (("wheels", "built_artifact_hashes"), ("wheelhouse", "staged_wheelhouse_hashes")):
    actual = {p.name: digest(p) for p in sorted((output / directory).iterdir()) if p.is_file()}
    if actual != manifest[key]:
        raise RuntimeError(f"{directory} changed during candidate verification")
print("Built candidates and staged wheelhouse remain byte-identical.")
PY

echo "Local candidate checks completed: $BT_OUTPUT_DIR"
echo "No publication, public-source availability, CI matrix, or account acceptance is implied."
