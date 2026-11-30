#!/bin/sh
perf_tmp=$(mktemp -d /tmp/backtrader-i78-perf-final-XXXXXX) || exit 1
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 BT_SKIP_PYTEST_TMP_CLEANUP=1 /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python -m pytest -p xdist.plugin -p pytest_asyncio.plugin -p pytest_mock.plugin tests -m 'performance and not trading and not live and not websocket and not simnow_serial' --ignore=tests/integration --ignore=tests/unit/core/test_parameter_performance.py --timeout=300 --basetemp="$perf_tmp" -n 0 -q -o addopts= --junitxml=/tmp/iteration78-implementation/candidate-ffeb01f9/performance-marked.xml > /tmp/iteration78-implementation/candidate-ffeb01f9/performance-marked.log 2>&1
perf_result=$?
printf '%s\n' "$perf_result" > /tmp/iteration78-implementation/candidate-ffeb01f9/performance-marked.exit
param_tmp=$(mktemp -d /tmp/backtrader-i78-params-perf-final-XXXXXX) || exit 1
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 BT_SKIP_PYTEST_TMP_CLEANUP=1 /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python -m pytest -p xdist.plugin -p pytest_asyncio.plugin -p pytest_mock.plugin tests/unit/core/test_parameter_performance.py --timeout=300 --basetemp="$param_tmp" -n 0 -q -o addopts= --junitxml=/tmp/iteration78-implementation/candidate-ffeb01f9/performance-parameters.xml > /tmp/iteration78-implementation/candidate-ffeb01f9/performance-parameters.log 2>&1
param_result=$?
printf '%s\n' "$param_result" > /tmp/iteration78-implementation/candidate-ffeb01f9/performance-parameters.exit
if [ "$perf_result" -ne 0 ] || [ "$param_result" -ne 0 ]; then exit 1; fi
