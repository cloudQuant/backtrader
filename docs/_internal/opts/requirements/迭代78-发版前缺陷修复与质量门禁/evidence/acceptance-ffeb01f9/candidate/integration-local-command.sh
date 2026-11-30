#!/bin/sh
# Prepared only; run after candidate freeze and explicit primary dispatch.
# Intentional: retain integration-marked tests inside the independently classified local files.
run_tmp=$(mktemp -d /tmp/backtrader-i78-local-integration-XXXXXX) || exit 1
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 BT_SKIP_PYTEST_TMP_CLEANUP=1 /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python -m pytest -p xdist.plugin -p pytest_asyncio.plugin -p pytest_mock.plugin \
  tests/integration/live/test_dual_mode_single_writer.py \
  tests/integration/live/test_legacy_retirement_and_migration.py \
  tests/integration/live/test_persistence_windows_w1_w2_w3.py \
  tests/integration/live/test_track2_five_component_sdk_integration.py \
  tests/integration/test_bokeh_module.py \
  tests/integration/test_hft_csv_orderbook_replay.py \
  tests/integration/test_improved_examples.py \
  tests/integration/test_iter75_p0_event_loop.py \
  tests/integration/test_iter75_p1_p2_contracts.py \
  tests/integration/test_iter75_p1_tickstore.py \
  tests/integration/test_iter75_p2_from_ticks.py \
  tests/integration/test_iter75_p2_mixstore.py \
  tests/integration/test_logging_lifecycle.py \
  tests/integration/test_notifications_lifecycle.py \
  tests/integration/test_plot_bokeh.py \
  tests/integration/test_plot_matplotlib.py \
  tests/integration/test_plot_plotly.py \
  tests/integration/test_plotly_enhancements.py \
  tests/integration/test_reports_module.py \
  tests/integration/test_trade_logger.py \
  tests/integration/test_trade_logger_report.py \
  tests/integration/test_trade_logger_runtime.py \
  -m 'not performance and not trading and not live and not websocket and not simnow_serial' --timeout=300 --basetemp="$run_tmp" -n 2 -q -o addopts= --junitxml=/tmp/iteration78-implementation/candidate-ffeb01f9/integration-local.xml > /tmp/iteration78-implementation/candidate-ffeb01f9/integration-local.log 2>&1
