#!/bin/sh
# Prepared only. Run from repository root after the primary freezes the candidate.
# Six former config fixtures are now public Git templates, per primary.
run_tmp=$(mktemp -d /tmp/backtrader-i78-offline-final-XXXXXX) || exit 1
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 BT_SKIP_PYTEST_TMP_CLEANUP=1 /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python -m pytest -p xdist.plugin -p pytest_asyncio.plugin -p pytest_mock.plugin tests -m 'not performance and not trading and not live and not integration and not websocket and not simnow_serial' --ignore=tests/integration --ignore=tests/unit/core/test_parameter_performance.py --timeout=300 --basetemp="$run_tmp" -n 4 -q -o addopts= --junitxml=/tmp/iteration78-implementation/candidate-ffeb01f9/offline-final.xml > /tmp/iteration78-implementation/candidate-ffeb01f9/offline-final.log 2>&1
