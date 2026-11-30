<div align="center">

# 🚀 Backtrader

**Professional Python Algorithmic Trading Backtesting Framework**

[![Version](https://img.shields.io/badge/Version-1.4.0-blue.svg)](https://github.com/cloudQuant/backtrader)
[![Python](https://img.shields.io/badge/Python-3.11%2B-green.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-GPLv3-orange.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#)

**English** | [**中文**](#-中文文档)

[📖 Documentation (EN)](https://backtrader.readthedocs.io/en/latest/) ·
[📖 中文文档](https://backtrader-zh.readthedocs.io/zh-cn/latest/) ·
[🌐 GitHub Pages](https://cloudquant.github.io/backtrader/)

[🐛 Report Bug](https://github.com/cloudQuant/backtrader/issues) ·
[💬 Discussions](https://github.com/cloudQuant/backtrader/discussions)

</div>

---

## Installation

Install the pure-Python package directly from PyPI:

```bash
pip install back-trader-python
```

> **Note**: `back-trader-python` is the PyPI distribution name; the import name remains `backtrader` (`import backtrader as bt`).

For the pybind11-accelerated C++ wheel (order-of-magnitude faster backtests):

```bash
pip install back-trader-cpp
```

https://pypi.org/project/back-trader-python/ · https://pypi.org/project/back-trader-cpp/

This repository and future `back-trader-python` builds require **Python 3.11 or later** on macOS, Windows, and Linux. Python 3.8–3.10 are no longer supported. The separate `back-trader-cpp` distribution has its own interpreter requirements.

## C++ and pybind11 Performance Highlights

- 117 strategy benchmark cases, with the C++ version reaching 117/117 success and 0 metric mismatches;
- C++ total-time median speedup: 128.82x;
- C++ run-time median speedup: 235.78x;
- pybind11 total-time median speedup: 43.39x;
- pybind11 run-time median speedup: 57.60x.

---

## 📋 Table of Contents

- [Installation](#installation)
- [C++ and pybind11 Performance Highlights](#c-and-pybind11-performance-highlights)
- [Performance Snapshot](#-performance-snapshot)
- [Introduction](#-introduction)
- [Project Ecosystem](#-project-ecosystem)
- [Key Features](#-key-features)
- [Quick Installation](#-quick-installation)
- [5-Minute Quickstart](#-5-minute-quickstart)
- [Core Concepts](#-core-concepts)
- [Built-in Components](#-built-in-components)
- [Advanced Topics](#-advanced-topics)
- [Project Architecture](#-project-architecture)
- [Live Trading Architecture](#-live-trading-architecture)
- [Testing](#-testing)
- [Repository Maintenance Notes](#-repository-maintenance-notes)
- [API Documentation](#-api-documentation)
- [FAQ](#-faq)
- [Contributing](#-contributing)
- [License](#-license)
- [中文文档](#-中文文档)
  - [实盘交易架构](#-实盘交易架构)

---

## ⚡ Performance Snapshot

The active `dev` branch carries the optimization work originally developed on the
`development` branch. Running the **full 1,271-strategy regression suite**
(`tests/functional/strategies`, `-n 8`) against the installed engine, `dev`
completes in **about half the time** of `master`.

### 📊 Benchmark Results (full strategy suite)

| Metric | Master Branch | Dev Branch | Improvement |
| --- | --- | --- | --- |
| **Total Execution Time** | 438.96s (7m18s) | 236.36s (3m56s) | **-46.2%** |
| **Speedup** | 1.00x | **1.86x** | ✓ |
| **Strategies Tested** | 1,271 | 1,271 | ✓ |
| **Test Pass Rate** | 100% (1271 passed) | 100% (1271 passed) | ✓ |

> *Benchmark: `pytest tests/functional/strategies -n 8` on identical hardware
> (macOS, Python 3.11, 8 parallel xdist workers). Master measured via
> `--use-installed-backtrader` against the master build.*

An earlier internal benchmark on a smaller 119-strategy sample showed a
comparable ~45% reduction (553.12s → 305.36s).

### 📈 Performance by Strategy Type

| Strategy Category | Avg Speedup | Example |
| --- | --- | --- |
| Simple MA Cross | 40-45% | `test_03_two_ma`: 2.6s → 1.5s |
| Multi-Indicator | 45-50% | `test_09_dual_thrust`: 59.2s → 26.9s |
| Multi-Data | 42-48% | `test_02_multi_extend_data`: 23.5s → 12.6s |
| Complex Strategies | 38-42% | `test_08_kelter_strategy`: 36.9s → 11.3s |

---

## 🎯 Introduction

Backtrader is a powerful and flexible Python framework for backtesting trading strategies.
This project is based on [backtrader](https://www.backtrader.com/) with extensive
optimizations and feature enhancements, supporting **low-frequency, mid-frequency, and
high-frequency** strategy development, backtesting, and live trading.

### Why Choose Backtrader?

| Comparison | Backtrader | Other Frameworks |
| --- | --- | --- |
| Learning Curve | ⭐⭐ Gentle | ⭐⭐⭐⭐ Steep |
| Development Efficiency | ⭐⭐⭐⭐⭐ Very High | ⭐⭐⭐ Average |
| Built-in Indicators | 50+ | 10-30 |
| Data Source Support | 20+ | 5-10 |
| Community Activity | ⭐⭐⭐⭐ Active | ⭐⭐ Average |
| Documentation | ⭐⭐⭐⭐⭐ Complete | ⭐⭐⭐ Average |

### Project Branches

- **`master`**: Original Backtrader baseline; only original-baseline bug, compatibility, and
  security hotfixes belong here
- **`dev`**: Daily development entry for routine features, fixes, tests, documentation, and
  refactors
- **`development`**: Improved and optimized release branch; controlled `dev` promotions and
  CI/CD run here

---

## 🌐 Project Ecosystem

The CloudQuant Backtrader ecosystem spans the core engine plus five companion
projects — AI-assisted strategy development (skills, MCP, agent), a web-based
research & trading platform, and a quantitative analytics library:

| Project | Description |
| --- | --- |
| [`cloudQuant/backtrader`](https://github.com/cloudQuant/backtrader) | **Core engine (this repository)** — high-performance Python framework for backtesting and live trading across all frequencies. |
| [`cloudQuant/backtrader-skills`](https://github.com/cloudQuant/backtrader-skills) | Offline author/review/test skills for AI agents — turns registered local datasets and typed `StrategySpec v1` specs into pytest strategies or three-file bundles, reviews candidates without importing them, and runs approved candidates in isolated child processes. |
| [`cloudQuant/backtrader-mcp`](https://github.com/cloudQuant/backtrader-mcp) | Local-first MCP server — typed tools, resources, and prompts for building and running reproducible strategies: immutable datasets, private drafts, and bounded subprocess runs with durable status and reports. |
| [`cloudQuant/backtrader-agent`](https://github.com/cloudQuant/backtrader-agent) | Offline-first strategy-authoring agent runtime — canonical strategy specifications, static review, hash-bound approvals, fixed child-process execution, and recoverable session provenance. |
| [`cloudQuant/backtrader_web`](https://github.com/cloudQuant/backtrader_web) | **"AI for Investor"** — Vue 3 + FastAPI web platform for the full strategy lifecycle: research, strategy generation, backtesting, paper trading, live execution, and market-data management. |
| [`cloudQuant/fincore`](https://github.com/cloudQuant/fincore) | Quantitative performance & risk analytics library — 150+ financial metrics, portfolio optimization, Monte Carlo simulation, and performance attribution. |

The three AI products (skills, MCP, agent) implement the same end-to-end
strategy workflow through different host integration surfaces; none requires
either of the other two. Install, test, release, and contribute to each product
in its own repository — the Backtrader core repository neither vendors nor
initializes those products.

Backtrader's scope is the strategy and backtesting runtime plus its Backtrader-side integration code. The other products in this table, along with `bt_api_py`, venue adapters, and server-side services, are maintained and delivered separately. This repository does not bundle or start them; the ecosystem list describes project boundaries and optional integrations, not a turnkey deployment or live-trading acceptance.

---

## ✨ Key Features

### 🚀 High-Performance Multi-Frequency Backtesting Engine

```text
Three backtesting modes supported:
├── runonce (Vectorized)    - Batch computation, optimal performance
├── runnext (Event-driven)  - Bar-by-bar, suitable for complex logic
└── Tick-level backtesting  - Tick data support with tick+bar mixed mode

Trading frequency spectrum:
├── Low-frequency   - Daily/weekly bars, position trading
├── Mid-frequency   - Minute/hour bars, intraday trading
└── High-frequency  - Tick-level data, market microstructure
```

### 📊 Rich Visualization

- **Plotly Interactive Charts**: Supports 100k+ data points with zoom, pan, hover
- **Bokeh Real-time Charts**: Real-time data updates and multi-tab support
- **Matplotlib Static Charts**: Classic plotting for papers and reports

### 📈 Professional Reports

One-click generation of professional reports including:

- Equity curves and drawdown charts
- Sharpe ratio, Calmar ratio, SQN rating
- Detailed trade statistics and P&L analysis
- Export to HTML, PDF, JSON formats

### 🔧 50+ Built-in Technical Indicators

Covering moving averages, momentum, volatility, trend indicators, and more.

### 🔄 Tick-Level & Mixed-Frequency Trading

- **Tick-level backtesting**: Process individual tick data for high-frequency strategy research
- **Tick + Bar mixed mode**: Combine tick and bar data in the same strategy
- **Seamless live trading**: Same strategy code works for backtesting and live trading
- **Full spectrum coverage**: Low-frequency (daily), mid-frequency (minute), and high-frequency (tick) — all unified

### 📝 TradeLogger - Real-time Trade Logging

Comprehensive observer for real-time logging during backtests:

- **Real-time file writing**: Logs are appended on every bar (not just at the end)
- **`current_position.json`**: Updated after each bar with the latest holdings
- **Strategy indicators**: Optionally log strategy-calculated indicators in data files
- **Configurable format**: Tab-separated `.log` (default) or standard `.csv`
- **MySQL persistence**: Order/trade/position logs saved to MySQL (`bt_order`, `bt_trade`, `bt_position`)
- **Generic in-memory report**: `snapshot()` provides a detached real-time status view and
  `final_report()` returns the immutable report frozen after the strategy stops. It works with
  any Backtrader broker, store, feed, or strategy and does not require file or MySQL logging.
  Core brokers expose cached cash, value, and positions through a local-only report-state API,
  so a snapshot does not trigger a live account request. This guarantee covers the in-memory
  report API; enabled legacy file sinks retain their own broker-read behavior.

```python
cerebro.addobserver(
    bt.observers.TradeLogger,
    obsname='trade_logger',
    log_dir='logs',
    log_indicators=True,
    file_format='log',          # 'log' or 'csv'
    # mysql_enabled=True,       # optional MySQL persistence
    # mysql_database='backtrder_web',
)

# Inside a strategy: self.stats.trade_logger.snapshot()
# After cerebro.run(): strategies[0].stats.trade_logger.final_report()
```

### 📦 Modular Architecture

Strategies, indicators, analyzers, and data sources can be independently extended.

### 🌍 20+ Data Source Support

CSV, Pandas, Yahoo Finance, Interactive Brokers, CCXT cryptocurrency, CTP futures, and more.

---

## 📥 Quick Installation

### Requirements

- **Python**: 3.11+
- **OS**: Windows / macOS / Linux
- **RAM**: 4GB+ recommended

### From PyPI (Primary)

```bash
pip install back-trader-python
```

Then `import backtrader as bt` — the distribution name is `back-trader-python`, the import name stays `backtrader`.

For the C++/pybind11-accelerated wheel: `pip install back-trader-cpp`.

### From Source (Developers)

```bash
git clone https://github.com/cloudQuant/backtrader.git
cd backtrader
pip install -r requirements.txt
pip install -U .
```

### Verify Installation

```python
import backtrader as bt
print(f"Backtrader version: {bt.__version__}")
# Output: Backtrader version: 1.4.0
```

### Run Tests

```bash
pytest tests -n 4
```

---

## 🎓 5-Minute Quickstart

### Step 1: Understand the Workflow

```text
┌─────────────┐    ┌─────────────┐    ┌─────────────┐
│  Prepare    │ -> │   Write     │ -> │    Run      │
│   Data      │    │  Strategy   │    │  Backtest   │
└─────────────┘    └─────────────┘    └─────────────┘
       │                  │                  │
       v                  v                  v
  CSV/Pandas/API    Extend Strategy    cerebro.run()
                    Implement next()
```

### Step 2: Write Your First Strategy

```python
import backtrader as bt


class SmaCrossStrategy(bt.Strategy):
    """Moving Average Crossover Strategy:

    - Buy when fast SMA crosses above slow SMA
    - Sell when fast SMA crosses below slow SMA
    """
    params = (
        ('fast_period', 10),
        ('slow_period', 30),
    )

    def __init__(self):
        self.fast_sma = bt.indicators.SMA(self.data.close, period=self.params.fast_period)
        self.slow_sma = bt.indicators.SMA(self.data.close, period=self.params.slow_period)
        self.crossover = bt.indicators.CrossOver(self.fast_sma, self.slow_sma)

    def next(self):
        if not self.position:
            if self.crossover > 0:
                self.buy()
        elif self.crossover < 0:
            self.close()
```

### Step 3: Prepare Data

```python
# Option 1: Load from CSV file
data = bt.feeds.GenericCSVData(
    dataname='your_data.csv',
    datetime=0, open=1, high=2, low=3, close=4, volume=5,
    openinterest=-1, dtformat='%Y-%m-%d',
)

# Option 2: Load from Pandas DataFrame
import pandas as pd
df = pd.read_csv('your_data.csv', parse_dates=['date'], index_col='date')
data = bt.feeds.PandasData(dataname=df)

# Option 3: Download from Yahoo Finance
from datetime import datetime
data = bt.feeds.YahooFinanceData(
    dataname='AAPL',
    fromdate=datetime(2020, 1, 1),
    todate=datetime(2023, 12, 31),
)

# Option 4: Load exchange-native crypto history from CryptoHFTData
# Install first with: pip install -e '.[cryptohftdata]'
data = bt.feeds.CryptoHFTData(
    dataname='BTCUSDT',
    exchange='binance_futures',
    fromdate=datetime(2026, 7, 1),
    todate=datetime(2026, 7, 2),
    timeframe=bt.TimeFrame.Minutes,
)
```

### Step 4: Run Backtest

```python
cerebro = bt.Cerebro()
cerebro.adddata(data)
cerebro.addstrategy(SmaCrossStrategy)
cerebro.broker.setcash(100000)
cerebro.broker.setcommission(commission=0.0003)

cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')

print(f'Starting: {cerebro.broker.getvalue():,.2f}')
results = cerebro.run()
print(f'Final:    {cerebro.broker.getvalue():,.2f}')

strat = results[0]
print(f"Sharpe: {strat.analyzers.sharpe.get_analysis().get('sharperatio', 'N/A')}")
print(f"Max DD: {strat.analyzers.drawdown.get_analysis()['max']['drawdown']:.2f}%")
```

### Step 5: Visualize Results

```python
# Plotly interactive charts (recommended)
cerebro.plot(backend='plotly', style='candle')

# Save to HTML
from backtrader.plot import PlotlyPlot
plotter = PlotlyPlot(style='candle')
figs = plotter.plot(results[0])
figs[0].write_html('backtest_chart.html')
```

---

## 📚 Core Concepts

### 1. Cerebro - The Engine

```python
cerebro = bt.Cerebro()
cerebro.adddata(data)
cerebro.addstrategy(Strategy)
cerebro.addanalyzer(Analyzer)
cerebro.broker.setcash(100000)
results = cerebro.run()
cerebro.plot()
```

### 2. Strategy

```python
class MyStrategy(bt.Strategy):
    params = (('period', 20),)

    def __init__(self):
        self.sma = bt.indicators.SMA(period=self.params.period)

    def next(self):
        if self.data.close[0] > self.sma[0]:
            self.buy()

    def notify_order(self, order):
        if order.status == order.Completed:
            print(f'Order executed at {order.executed.price}')
```

### 3. Lines - Data Structure

```python
self.data.close[0]     # Current bar
self.data.close[-1]    # Previous bar
self.data.open[0]      # Current open
self.data.high[0]      # Current high
self.data.volume[0]    # Current volume
```

### 4. Order Types

```python
self.buy()                                    # Market buy
self.sell(price=100, exectype=bt.Order.Limit) # Limit sell
self.buy_bracket(price=100, stopprice=95, limitprice=110)  # Bracket order
self.order_target_percent(target=0.5)         # Target 50% position
```

---

## 📦 Built-in Components

### Technical Indicators (50+)

| Category | Indicators |
| --- | --- |
| **Moving Averages** | SMA, EMA, WMA, DEMA, TEMA, KAMA, HMA, ZLEMA |
| **Momentum** | RSI, ROC, Momentum, Williams %R, Ultimate Oscillator |
| **Volatility** | ATR, Bollinger Bands, Standard Deviation |
| **Trend** | ADX, Aroon, Parabolic SAR, Ichimoku, DPO |
| **Oscillators** | MACD, Stochastic, CCI, TSI, TRIX |

### Analyzers (17+)

| Analyzer | Purpose |
| --- | --- |
| `SharpeRatio` | Risk-adjusted returns |
| `DrawDown` | Maximum drawdown |
| `TradeAnalyzer` | Trade statistics |
| `Returns` | Return analysis |
| `SQN` | System Quality Number |

### Data Sources (20+)

| Data Source | Description |
| --- | --- |
| `GenericCSVData` | Generic CSV files |
| `PandasData` | Pandas DataFrame |
| `YahooFinanceData` | Yahoo Finance |
| `IBData` | Interactive Brokers |
| `CCXTFeed` | Cryptocurrency |

---

## 🔬 Advanced Topics

### Parameter Optimization

```python
cerebro.optstrategy(
    SmaCrossStrategy,
    fast_period=range(5, 20, 5),
    slow_period=range(20, 60, 10),
)
results = cerebro.run(maxcpus=4)
```

### Multiple Data Sources

```python
cerebro.adddata(data1)
cerebro.adddata(data2)

# In strategy
price1 = self.datas[0].close[0]
price2 = self.datas[1].close[0]
```

### Custom Indicators

```python
class MyIndicator(bt.Indicator):
    lines = ('myline',)
    params = (('period', 20),)

    def __init__(self):
        self.lines.myline = bt.indicators.SMA(self.data, period=self.params.period)
```

### Professional Reports

```python
cerebro.add_report_analyzers(riskfree_rate=0.02)
cerebro.run()
cerebro.generate_report('report.html', user='Trader', memo='Strategy Report')
```

### Logging

Backtrader uses a single logging entry point and is **silent by default** — it
emits nothing until you opt in, and it never touches the root logger or a host
application's logging setup.

```python
import backtrader as bt

# Opt in: console + optional rotating file. Idempotent.
bt.configure_logging(level="INFO", log_file="run.log")

logger = bt.get_logger(__name__)      # -> "backtrader.<module>"
logger.info("strategy started")

bt.set_level("DEBUG")                 # raise verbosity at runtime
bt.reset_logging()                    # back to the silent default (tests)
```

| Level | When |
| --- | --- |
| `CRITICAL` | engine cannot continue |
| `ERROR` | recoverable failure (order rejected, data load failed) |
| `WARNING` | degraded / auto-corrected behavior |
| `INFO` | milestones (start/stop, fills) |
| `DEBUG` | per-bar diagnostics |

Framework code routes through `backtrader.utils.log_message.get_logger` rather
than the stdlib `logging` directly. See `docs/LOGGING_GUIDELINES.md` for the
full conventions (hot-path guard, exception-logging rules, print-vs-logging).

### Notification Delivery

Backtrader can deliver opt-in strategy notifications to DingTalk, WeCom, Feishu,
Telegram, email, Slack, Discord, ntfy, Gotify, Bark, generic webhooks, and
session-anchored WeChat ClawBot / QQ bots. It is **silent by default** and is a
best-effort alerting path, not a delivery guarantee.

```python
import os
import backtrader as bt

bt.configure_notifications([
    {"channel": "dingtalk", "access_token": os.environ["BT_DINGTALK_TOKEN"]},
    {"channel": "telegram", "bot_token": os.environ["BT_TELEGRAM_TOKEN"],
     "chat_id": os.environ["BT_TELEGRAM_CHAT_ID"]},
], dedup_cooldown=300.0)

class AlertingStrategy(bt.Strategy):
    def next(self):
        if self.signal[0] > 0:
            # Async by default: safe for next(); it includes strategy, feed, and backtest time.
            self.send_message("entry signal", level="warning", dedup_key="entry-signal")

    def stop(self):
        # Use synchronous delivery only in a low-frequency path when you need the result now.
        result = self.send_message("backtest finished", wait=True, timeout=3.0)
        print(result.outcomes)

# After cerebro.run(): wait for queued asynchronous messages before a controlled shutdown.
bt.flush_notifications(timeout=10.0)
```

Each configured channel has its own bounded queue and worker, so a throttled
channel does not block another. `wait=True` performs network I/O and should not
be used in `next()` or a tick loop. `notification_stats()` exposes local
success/failure/retry/drop counters. WeChat ClawBot and QQ require an inbound
session anchor before they can send; verify real delivery manually with your own
credentials. The full channel matrix, environment-variable setup, error
categories, and security rules are in
[`docs/NOTIFICATIONS_GUIDELINES.md`](docs/NOTIFICATIONS_GUIDELINES.md) and the
[Read the Docs notification guide](https://backtrader.readthedocs.io/en/latest/user-guide/notifications.html).

---

## 🏗 Project Architecture

```text
backtrader/
├── backtrader/           # Core codebase
│   ├── cerebro.py        # Main engine
│   ├── strategy.py       # Strategy base
│   ├── indicator.py      # Indicator base
│   ├── analyzer.py       # Analyzer base
│   ├── feed.py           # Data feed base
│   ├── broker.py         # Broker base
│   ├── indicators/       # 52 technical indicators
│   ├── analyzers/        # 17 analyzers
│   ├── feeds/            # 21 data sources
│   ├── notifications/    # Opt-in human-facing alert delivery
│   ├── plot/             # Visualization
│   └── reports/          # Report generation
├── examples/             # Example code
├── tests/                # Test cases (3,200+ tests)
├── scripts/              # Install, test, benchmark, and maintenance helpers
└── docs/                 # Documentation
```

---

## 🔌 Live Trading Architecture

The live-trading stack starts with Backtrader's `BtApiFeed`, `BtApiStore`, and
`BtApiBroker`. The bracketed packages below are optional deployment choices;
the diagram shows their roles in the overall architecture rather than a fixed
call sequence for every market-data update or order.

Backtrader owns the strategy engine and its Feed/Store/Broker interfaces. Its live-connectivity adapters are `BtApiFeed`, `BtApiStore`, and `BtApiBroker`; the exchange SDK, venue adapters, and Gateway/Execution/Risk/Monitor service hosts are separate packages or deployments.

Two explicit service bridges are also present: `ServiceReadProxy` is read-only, while `ServiceExecutionSession` is opt-in and currently limited to ordinary bar-mode runs. They require compatible SDKs and deployment configuration; Backtrader does not embed or start the external service hosts. See the [read-proxy guide](docs/source/developer-guide/optional-service-read-proxy.md) and [execution-session guide](docs/source/developer-guide/optional-service-execution-session.md).

The bracketed packages below are optional deployment choices. Treat the arrows as an ownership/integration sketch, not a required runtime path or proof that a route is deployed. The [Trading System Architecture](docs/TRADING_SYSTEM_ARCHITECTURE.md) document separates current capabilities from planned directions; planned items are not implemented or enabled features.

```text
Backtrader (BtApiFeed / BtApiStore / BtApiBroker)
    → [bt_api_gateway]
        └─ [bt_api_transport_zmq: pyzmq transport]
    → [bt_api_execution]
    → [bt_api_risk]
    → [bt_api_monitor]
    → bt_api_py → bt_api_base
    → bt_api_ctp | bt_api_ib_web | bt_api_mt5 | bt_api_okx | bt_api_binance | ...
```

**GitHub repositories:**
[`backtrader`](https://github.com/cloudQuant/backtrader) →
[`bt_api_gateway`](https://github.com/cloudQuant/bt_api_gateway)
(transport: [`bt_api_transport_zmq`](https://github.com/cloudQuant/bt_api_transport_zmq)) →
[`bt_api_execution`](https://github.com/cloudQuant/bt_api_execution) →
[`bt_api_risk`](https://github.com/cloudQuant/bt_api_risk) →
[`bt_api_monitor`](https://github.com/cloudQuant/bt_api_monitor) →
[`bt_api_py`](https://github.com/cloudQuant/bt_api_py) →
[`bt_api_base`](https://github.com/cloudQuant/bt_api_base) →
[`bt_api_ctp`](https://github.com/cloudQuant/bt_api_ctp) |
[`bt_api_ib_web`](https://github.com/cloudQuant/bt_api_ib_web) |
[`bt_api_mt5`](https://github.com/cloudQuant/bt_api_mt5) |
[`bt_api_okx`](https://github.com/cloudQuant/bt_api_okx) |
[`bt_api_binance`](https://github.com/cloudQuant/bt_api_binance).

**Other venue repositories:**
[`bt_api_bitget`](https://github.com/cloudQuant/bt_api_bitget) ·
[`bt_api_bybit`](https://github.com/cloudQuant/bt_api_bybit) ·
[`bt_api_coinbase`](https://github.com/cloudQuant/bt_api_coinbase) ·
[`bt_api_dydx`](https://github.com/cloudQuant/bt_api_dydx) ·
[`bt_api_gateio`](https://github.com/cloudQuant/bt_api_gateio) ·
[`bt_api_htx`](https://github.com/cloudQuant/bt_api_htx) ·
[`bt_api_hyperliquid`](https://github.com/cloudQuant/bt_api_hyperliquid) ·
[`bt_api_kraken`](https://github.com/cloudQuant/bt_api_kraken) ·
[`bt_api_mexc`](https://github.com/cloudQuant/bt_api_mexc).

- **Gateway and transport:** `bt_api_gateway` can forward market data and
  account information. `bt_api_transport_zmq` uses `pyzmq` for that forwarding;
  other middleware transports may be added later. Without a gateway, the SDK
  connects to the exchange adapter directly.
- **Execution and risk:** When selected, `bt_api_execution` receives orders and
  cancellations for centralized execution. When selected, `bt_api_risk`
  applies admission controls to new orders. In Gateway mode, strategy-initiated
  cancellations go directly to Gateway without waiting for a Risk decision.
- **Monitoring:** `bt_api_monitor` observes account, strategy, order, and
  cancellation state; it consumes status and events rather than acting as a
  serial order-forwarding hop.
- **Exchange integration:** `bt_api_py` exposes the unified exchange interface,
  `bt_api_base` supplies shared exchange infrastructure, and the venue packages
  implement exchange-specific connectivity.

Market data and account information flow back toward the Backtrader feed/store;
orders and cancellations flow toward the selected exchange adapter. This is a
composable architecture, not a claim that every optional route is deployed or
approved for live trading. In particular, CTP live writes remain closed.

---

## 🧪 Testing

The repository ships with **3,200+ tests** covering unit, functional,
integration, and performance suites. The functional strategy directory alone
contains **1,271 inlined regression tests** spanning 22 strategy categories
(trend following, mean reversion, asset allocation, machine learning, options,
pairs trading, etc.).

The complete test collection includes optional SDK integration modules. Install
the development and pinned SDK test profile before running the full test tiers:

```bash
python -m pip install -e ".[dev]" -r requirements-ci-sdk.txt
```

The pinned candidates must be available from your approved package source.
Missing candidates fail installation; a sibling SDK checkout is not release
installation evidence. Core/backtest consumers can still install the base
package without SDK extras. The dedicated core compatibility CI job verifies
that dependency boundary.

### Test Tiers (Fast / Slow / Full)

The strategy regression suite is large (~10 min for the full run), so tests are
split into tiers by measured per-file duration. The fastest ~35% of strategy
tests stay in the fast loop; the slowest ~65% are auto-tagged `slow` (no test
files are edited — the split is applied dynamically from a committed durations
file in `conftest.py`).

```bash
# Fast dev loop: all non-strategy tests + the fastest ~35% of strategy tests.
# Best for "did my change break anything" iteration.
make test-fast            # pytest tests -m "not slow and not performance" --timeout=300 -n 4 -q

# Slow tier: only the slowest ~65% of strategy tests that test-fast skips.
make test-slow            # pytest tests -m slow --timeout=300 -n 4 -q

# Strategy regression only (all 1,271 strategy tests).
make test-strategies      # pytest tests/functional/strategies --timeout=300 -n 4 -q

# Full suite — functional tests followed by the serial performance gate.
make test-all             # pytest tests -m "not performance" --timeout=300 -n 4 -q
```

After the functional run, `test-fast` also runs the serial `test-performance` gate (`-n 0`).

These Makefile lanes default to four xdist workers and a 300-second per-test
watchdog. Set `BT_TEST_WORKERS=0` for serial execution or choose another worker
count; set `BT_TEST_TIMEOUT` to change the per-test limit. The duration refresh
script uses the same worker and timeout settings, plus a two-hour process
limit. The timeout option is provided by the `pytest-timeout` development
dependency.

```bash
BT_TEST_WORKERS=0 make test-strategies
BT_TEST_WORKERS=8 BT_TEST_TIMEOUT=600 make test-fast
```

Tune how many strategy tests stay in the fast loop with `BT_SLOW_PERCENTILE`
(default `35`, i.e. keep the fastest 35%):

```bash
# Stricter sub-3-minute loop — keep only the fastest ~25% of strategy tests
BT_SLOW_PERCENTILE=25 make test-fast

# Broader coverage — keep the fastest ~50%
BT_SLOW_PERCENTILE=50 make test-fast
```

Refresh the duration data after adding/removing strategy tests:

```bash
python scripts/refresh_strategy_durations.py
```

`--from-log` accepts a complete successful pytest console log with strategy
duration rows. Failed or truncated logs leave the existing duration file intact.

### Run All Tests Directly

```bash
pytest tests -n 8

# Wrapper scripts live under scripts/
bash scripts/run_tests.sh -n 8
scripts\run_tests.bat -n 8
```

### Helper Scripts

Root-level install and test wrappers have been consolidated under `scripts/`.
Use these paths from the repository root:

```bash
bash scripts/install_unix.sh
scripts\install_win.bat
bash scripts/run_tests.sh
scripts\run_tests.bat
```

`mypy-report.txt` is a CI-generated temporary file. It is intentionally not
tracked; the GitHub Actions mypy gate recreates it during each lint job.

### Run a Specific Category

```bash
# Run only the strategies suite (1,271 tests, ~4 minutes on `dev`, ~7 on `master`)
pytest tests/functional/strategies -n 8

# Run a single strategy file
pytest tests/functional/strategies/others/test_0019_pattern_detection.py

# Run only the slow / fast tier explicitly
pytest tests -m slow -n 8
pytest tests -m "not slow" -n 8
```

### Choosing Which `backtrader` to Test Against

When you run pytest from the repository root, `import backtrader` resolves to
the local repo copy by default (the `backtrader/` directory next to
`conftest.py`). This is what you want during development.

If you also have an older or release version installed via
`pip install backtrader`, you can switch the test suite to that copy on demand:

```bash
# Default — uses the local repo copy (development)
pytest tests/functional/strategies -n 8

# Switch to the installed (site-packages) copy via env var
BACKTRADER_USE_INSTALLED=1 pytest tests/functional/strategies -n 8

# Or via CLI flag
pytest tests/functional/strategies -n 8 --use-installed-backtrader
```

The active `backtrader.__file__` is printed in the pytest session header so
you can confirm which copy each run picked up. The switch works under
`pytest-xdist` parallel mode as well.

### Test Data

Test fixtures live under `tests/datas/`. The MT5-formatted daily CSVs live in
`tests/datas/mt5_1d_data/` and cover the symbols referenced by the inlined
regression suite (XAUUSD, XAGUSD, IVV, IEF, GLD, IWM, etc.).

---

## Repository Maintenance Notes

- Contributors and AI assistants should read the [repository responsibilities
  guide](docs/source/developer-guide/repository-responsibilities_zh.md) before
  changing files; it defines ownership boundaries and records known mismatches.
- The canonical changelog is [`CHANGELOG.md`](CHANGELOG.md). Historical
  `ChangeLog.md` and version-specific root changelog files were consolidated.
- Generated reports such as `mypy-report.txt` are ignored and should not be
  committed.
- Legacy local workflow metadata under `.windsurf/workflows` and obsolete
  `.kiro/steering` files are not part of the tracked project guidance.
- Helper entrypoints are kept in `scripts/`; avoid reintroducing duplicate
  root-level install or test scripts.

---

## 📖 API Documentation

### Online Documentation

- **ReadTheDocs (EN)**: <https://backtrader.readthedocs.io/en/latest/>
- **ReadTheDocs (ZH)**: <https://backtrader-zh.readthedocs.io/zh-cn/latest/>
- **GitHub Pages**: <https://cloudquant.github.io/backtrader/>

### Build Local Documentation

```bash
cd docs
pip install -r requirements.txt
make html
make serve
```

### Quick API Reference

```python
import backtrader as bt

# Cerebro
cerebro = bt.Cerebro()
cerebro.adddata(data)
cerebro.addstrategy(Strategy)
cerebro.broker.setcash(100000)
results = cerebro.run()
cerebro.plot()

# Strategy methods
self.buy(size=100)
self.sell(size=100)
self.close()
self.order_target_percent(target=0.5)

# Common indicators
bt.indicators.SMA(data, period=20)
bt.indicators.RSI(data, period=14)
bt.indicators.MACD(data)
bt.indicators.BollingerBands(data)
```

---

## ❓ FAQ

### Q1: How to set slippage?

```python
cerebro.broker.set_slippage_fixed(0.01)  # Fixed slippage
cerebro.broker.set_slippage_perc(0.001)  # Percentage slippage
```

### Q2: How to limit trade size?

```python
class FixedSizer(bt.Sizer):
    params = (('stake', 100),)

    def _getsizing(self, comminfo, cash, data, isbuy):
        return self.params.stake


cerebro.addsizer(FixedSizer, stake=100)
```

### Q3: How to get all transactions?

```python
cerebro.addanalyzer(bt.analyzers.Transactions, _name='txn')
results = cerebro.run()
transactions = results[0].analyzers.txn.get_analysis()
```

### Q4: Backtest too slow?

```python
cerebro.run(runonce=True)  # Use vectorized mode (default)
cerebro.run(maxcpus=4)     # Use multiprocessing for optimization
```

---

## 🤝 Contributing

We welcome contributions to improve code quality, fix bugs, and enhance performance.

### 🐛 Reporting Indicator Discrepancies

If you find that the `dev` branch produces different results than `master`
for the same strategy, this likely indicates an indicator calculation bug.
Please help us fix it.

### 📝 Pull Request Guidelines

#### 1. Create a Test Case

Add a new test case that:

- ✅ Passes on **both** `master` and `dev` branches
- ✅ Demonstrates the bug or validates the fix
- ✅ Includes clear assertions and expected values

```python
# Example: tests/functional/strategies/<category>/test_NNNN_your_indicator.py
import backtrader as bt


class TestYourIndicator(bt.Strategy):
    def __init__(self):
        self.indicator = bt.indicators.YourIndicator(self.data)

    def next(self):
        # Add assertions to validate correctness
        pass


def test_your_indicator():
    cerebro = bt.Cerebro()
    # ... setup and run
    assert result == expected_value
```

#### 2. Run Code Quality Checks

```bash
# Option 1: Run the full optimization script (recommended)
bash scripts/optimize_code.sh

# Option 2: Run tests manually
pytest tests -n 4
```

Both must pass without errors.

#### 3. Verify All Tests Pass

```bash
pytest tests -n 4 -v
```

Expected output: all 3,200+ tests pass.

#### 4. (Optional) Test Against the Installed Package

If you want to validate that the installed wheel still works (for example,
before publishing a release), see [Testing → Choosing Which backtrader to
Test Against](#choosing-which-backtrader-to-test-against).

#### 5. Submit Your PR

1. Fork the repository
2. Create a feature branch: `git checkout -b fix/indicator-name`
3. Commit your changes: `git commit -m "fix: correct calculation in YourIndicator"`
4. Push to your fork: `git push origin fix/indicator-name`
5. Open a Pull Request with:
   - Clear description of the issue
   - Reference to the test case
   - Explanation of the fix

### 🎯 Contribution Areas

We especially welcome contributions in:

- 🐛 **Bug Fixes**: Indicator calculation errors, edge cases
- ✅ **Test Coverage**: Additional test cases for existing indicators
- 📊 **Performance**: Further optimization opportunities
- 📚 **Documentation**: Improved examples and tutorials
- 🔧 **Features**: New indicators, analyzers, or data feeds

### 💡 Best Practices

- Write clear, self-documenting code
- Add docstrings to all public methods
- Follow existing code style (enforced by `ruff` and `black`)
- Keep changes focused and atomic
- Update documentation when adding features

---

## ⚠️ Disclaimer and Usage Risks (Review Draft)

Algorithmic trading can cause losses; historical performance and backtest results do not predict future performance. Independently verify results and test before live trading.
The proposed [disclaimer and usage-risk notice](DISCLAIMER.md) is a review draft and is not in effect. Its full text is in Chinese; see the [license review notes](LICENSE-REVIEW.md) for status and scope.
This project continues under [GPLv3](LICENSE), preserving the existing GPL warranty and liability provisions and all existing copyright notices and third-party license rights. The draft adds no conditions on use.

---

## 📄 License

This project is licensed under [GPLv3](LICENSE).

---

## 📞 Contact

- **GitHub**: <https://github.com/cloudQuant/backtrader>
- **Gitee**: <https://gitee.com/yunjinqi/backtrader>
- **Author Blog**: <https://yunjinqi.blog.csdn.net/>
- **ReadTheDocs (EN)**: <https://backtrader.readthedocs.io/en/latest/>
- **ReadTheDocs (ZH)**: <https://backtrader-zh.readthedocs.io/zh-cn/latest/>
- **GitHub Pages**: <https://cloudquant.github.io/backtrader/>

---

<div align="center">

**If this project helps you, please give us a ⭐ Star!**

</div>

---

# 📖 中文文档

[**English**](#-backtrader) | **中文**

---

## ⚡ 性能概览

当前活跃的 `dev` 分支承接了原 `development` 分支上的优化工作。在**完整的 1,271 个策略
回归套件**（`tests/functional/strategies`，`-n 8`）上，`dev` 分支的总执行时间相比
`master` 分支**几乎缩短一半**。

### 📊 基准测试结果（完整策略套件）

| 指标 | Master 分支 | Dev 分支 | 提升幅度 |
| --- | --- | --- | --- |
| **总执行时间** | 438.96 秒（7分18秒） | 236.36 秒（3分56秒） | **-46.2%** |
| **加速比** | 1.00x | **1.86x** | ✓ |
| **测试策略数** | 1,271 | 1,271 | ✓ |
| **测试通过率** | 100%（1271 passed） | 100%（1271 passed） | ✓ |

> *基准测试：在相同硬件上运行 `pytest tests/functional/strategies -n 8`（macOS，
> Python 3.11，8 个并行 xdist 进程）。Master 通过 `--use-installed-backtrader`
> 指向 master 构建版本测得。*

更早期在 119 个策略小样本上的内部基准也得到了相近的约 45% 降幅（553.12 秒 → 305.36 秒）。

### 🔧 核心优化项

1. **移除元编程开销**
   - 消除动态元类属性拦截机制
   - 采用显式描述符参数系统
   - 结果：属性访问开销降低约 40%
2. **经纪商性能增强**
   - 移除 `BackBroker` 和 `CommInfoBase` 的全局 `__getattribute__` 重载
   - 在热路径（`BackBroker.next()`、`_get_value()`）实现本地参数缓存
   - 缓存高频访问参数（`mult`、`cash`、`stocklike`）
   - 结果：经纪商操作速度提升 42.5%
3. **指标计算优化**
   - 优化布林带 `once()` 方法，使用更快的 NaN 检查
   - 减少冗余数组边界检查
   - 缓存数学函数和常量
   - 结果：指标计算速度提升 15-20%
4. **减少内置函数调用**
   - 最小化热路径中的 `isinstance()`、`hasattr()`、`len()` 调用
   - 在适当场景使用类型恒等检查
   - 结果：Python 层面开销降低约 10%

### 📈 不同策略类型的性能提升

| 策略类别 | 平均加速 | 示例 |
| --- | --- | --- |
| 简单均线交叉 | 40-45% | `test_03_two_ma`: 2.6 秒 → 1.5 秒 |
| 多指标策略 | 45-50% | `test_09_dual_thrust`: 59.2 秒 → 26.9 秒 |
| 多数据源 | 42-48% | `test_02_multi_extend_data`: 23.5 秒 → 12.6 秒 |
| 复杂策略 | 38-42% | `test_08_kelter_strategy`: 36.9 秒 → 11.3 秒 |

---

## 🎯 项目简介

Backtrader 是一个功能强大、灵活易用的 Python 量化交易回测框架。本项目基于
[backtrader](https://www.backtrader.com/) 进行了大量优化和功能扩展，支持
**低频、中频、高频** 全频段交易策略的研发、回测与实盘交易。

### 为什么选择 Backtrader？

| 对比项 | Backtrader | 其他框架 |
| --- | --- | --- |
| 学习曲线 | ⭐⭐ 平缓 | ⭐⭐⭐⭐ 陡峭 |
| 策略开发效率 | ⭐⭐⭐⭐⭐ 极高 | ⭐⭐⭐ 一般 |
| 内置指标数量 | 50+ | 10-30 |
| 数据源支持 | 20+ | 5-10 |

### 项目分支

- **`master`**：原始 Backtrader 基线；仅接收可在原始基线复现的 bug、兼容性与安全热修复
- **`dev`**：日常开发入口，承载常规功能、修复、测试、文档与重构
- **`development`**：改进与优化版本的发布分支；受控的 `dev` 提升和 CI/CD 在此执行

---

## 🌐 项目生态

CloudQuant Backtrader 生态由核心引擎与五个配套项目组成——AI 辅助策略开发
（Skills / MCP / Agent）、Web 化研究交易平台与量化分析库：

| 项目 | 简介 |
| --- | --- |
| [`cloudQuant/backtrader`](https://github.com/cloudQuant/backtrader) | **核心引擎（本仓库）** — 高性能 Python 回测与实盘交易框架，覆盖低频、中频、高频全频段。 |
| [`cloudQuant/backtrader-skills`](https://github.com/cloudQuant/backtrader-skills) | 面向 AI Agent 的离线编写/审查/测试 Skills — 把已登记的本地数据集与 typed `StrategySpec v1` 规格转为 pytest 策略或三文件策略包，不导入即可静态审查，并在隔离子进程中运行已批准候选。 |
| [`cloudQuant/backtrader-mcp`](https://github.com/cloudQuant/backtrader-mcp) | 本地优先的 MCP Server — 用 typed tools、resources、prompts 构建和运行可复现策略：不可变数据集、私有草稿、有界子进程运行及持久化状态与报告。 |
| [`cloudQuant/backtrader-agent`](https://github.com/cloudQuant/backtrader-agent) | 离线优先的策略编写 Agent 运行时 — 规范策略规格、静态审查、哈希绑定审批、固定子进程执行与可恢复会话溯源。 |
| [`cloudQuant/backtrader_web`](https://github.com/cloudQuant/backtrader_web) | **"AI for Investor"** — Vue 3 + FastAPI 的全周期策略管理 Web 平台：研究、策略生成、回测分析、模拟盘、实盘执行与行情数据管理。 |
| [`cloudQuant/fincore`](https://github.com/cloudQuant/fincore) | 量化绩效与风险分析库 — 150+ 金融指标、组合优化、蒙特卡洛模拟与绩效归因。 |

三个 AI 产品（Skills / MCP / Agent）只是宿主接入形态不同，任意一个都不依赖另外两个
才能完成闭环；其 README 均说明面向 Claude Code、Codex、OpenCode 和 OpenClaw 的接入
路径。请在各自仓库中安装、测试、发布和贡献；本 Backtrader 核心仓库既不内嵌也不
初始化这些产品。

Backtrader 本仓主要负责策略与回测运行时，以及 Backtrader 侧的集成代码。表中其他产品，以及下文提到的 `bt_api_py`、交易所适配包和服务端服务，都由独立仓库或分发包维护；本仓不打包它们，也不负责启动这些项目。生态列表说明项目边界与可选集成，不代表安装 Backtrader 即可获得完整部署或实盘验收。

---

## ✨ 核心特性

- 🚀 **高性能多频段回测引擎**：支持向量化、事件驱动和 Tick 级别三种模式
- 🔄 **Tick 级别回测与混合交易**：支持 Tick 数据回测、Tick + Bar 混合模式，打通低频、中频、高频全频段交易
- 📊 **丰富的可视化**：Plotly 交互图表、Bokeh 实时图表
- 📈 **专业回测报告**：一键生成 HTML/PDF/JSON 格式报告
- 🔧 **50+ 内置技术指标**：均线、动量、波动率、趋势等
- 📝 **TradeLogger 实时日志**：回测过程中实时记录订单、交易、持仓、行情数据，支持 MySQL 持久化
- 📦 **模块化架构**：策略、指标、分析器可独立扩展
- 🌍 **20+ 数据源支持**：CSV、Pandas、Yahoo、IB、CCXT、CTP 期货等
- 🔗 **回测与实盘无缝衔接**：同一套策略代码可直接用于回测和实盘交易

---

## 📥 快速安装

> **注意**：纯 Python 版 `cloudQuant/backtrader` 从源码安装。pybind11 wheel 可使用
> `pip install back-trader-cpp` 直接安装。

```bash
# 从 GitHub 克隆
git clone https://github.com/cloudQuant/backtrader.git
cd backtrader
pip install -r requirements.txt
pip install -U .

# 或从 Gitee 镜像克隆
git clone https://gitee.com/yunjinqi/backtrader.git
cd backtrader
pip install -r requirements.txt
pip install -U .

# 验证安装
python -c "import backtrader as bt; print(bt.__version__)"
```

---

## 🎓 5 分钟入门

```python
import backtrader as bt


# 定义策略
class SmaCrossStrategy(bt.Strategy):
    params = (('fast', 10), ('slow', 30))

    def __init__(self):
        fast_sma = bt.indicators.SMA(period=self.params.fast)
        slow_sma = bt.indicators.SMA(period=self.params.slow)
        self.crossover = bt.indicators.CrossOver(fast_sma, slow_sma)

    def next(self):
        if not self.position and self.crossover > 0:
            self.buy()
        elif self.position and self.crossover < 0:
            self.close()


# 创建引擎
cerebro = bt.Cerebro()
cerebro.adddata(data)
cerebro.addstrategy(SmaCrossStrategy)
cerebro.broker.setcash(100000)

# 运行回测
results = cerebro.run()
cerebro.plot(backend='plotly')
```

---

## 📝 日志

Backtrader 提供**统一的日志入口**，且**默认完全静默**——不主动调用就没有任何
输出，也不会修改 root logger 或干扰宿主程序的日志配置。

```python
import backtrader as bt

# 开启日志：控制台 + 可选滚动文件，幂等
bt.configure_logging(level="INFO", log_file="run.log")

logger = bt.get_logger(__name__)      # -> "backtrader.<模块名>"
logger.info("strategy started")

bt.set_level("DEBUG")                 # 运行时调高日志级别
bt.reset_logging()                    # 还原到默认静默状态（测试用）
```

| 级别 | 使用场景 |
| --- | --- |
| `CRITICAL` | 引擎无法继续 |
| `ERROR` | 可恢复的失败（订单被拒、数据加载失败） |
| `WARNING` | 降级 / 自动修正行为 |
| `INFO` | 里程碑事件（启动/结束、成交） |
| `DEBUG` | 每根 bar 的诊断信息 |

框架内部统一通过 `backtrader.utils.log_message.get_logger` 获取 logger，而非
直接 `import logging`。完整规范（热路径守护、异常日志写法、print 取舍）见
`docs/LOGGING_GUIDELINES.md`。

### 通知外发

Backtrader 支持向钉钉、企业微信、飞书、Telegram、邮箱、Slack、Discord、ntfy、
Gotify、Bark、通用 Webhook，以及会话锚定的微信 ClawBot / QQ 机器人发送**显式配置**
的通知。默认完全静默；通知是尽力而为的告警通道，并不构成送达保证。

```python
import os
import backtrader as bt

bt.configure_notifications([
    {"channel": "dingtalk", "access_token": os.environ["BT_DINGTALK_TOKEN"]},
    {"channel": "telegram", "bot_token": os.environ["BT_TELEGRAM_TOKEN"],
     "chat_id": os.environ["BT_TELEGRAM_CHAT_ID"]},
], dedup_cooldown=300.0)

class AlertingStrategy(bt.Strategy):
    def next(self):
        if self.signal[0] > 0:
            # 默认异步，可在 next() 中使用；自动附加策略、数据源和回测时间。
            self.send_message("entry signal", level="warning", dedup_key="entry-signal")

    def stop(self):
        # 只有在 stop() 等低频路径才使用同步发送和每请求 timeout。
        result = self.send_message("backtest finished", wait=True, timeout=3.0)
        print(result.outcomes)

# cerebro.run() 后，在受控退出前等待异步队列排空。
bt.flush_notifications(timeout=10.0)
```

每个渠道实例各自拥有有界队列和 worker，一个渠道限流不会阻塞另一个渠道；
`wait=True` 会执行网络 I/O，不能放进 `next()` 或 tick 热路径。可以用
`notification_stats()` 查看本地成功、失败、重试与丢弃计数。微信 ClawBot 与 QQ
必须先建立入站会话锚点；真实送达须使用自己的凭据手动验证。完整的渠道配置、
环境变量、错误分类和安全要求请见
[`docs/NOTIFICATIONS_GUIDELINES.md`](docs/NOTIFICATIONS_GUIDELINES.md) 与
[Read the Docs 通知指南](https://backtrader-zh.readthedocs.io/zh-cn/latest/user-guide/notifications_zh.html)。

---

## 🔌 实盘交易架构

实盘链路从 Backtrader 的 `BtApiFeed`、`BtApiStore` 和 `BtApiBroker` 开始。
方括号中的组件可按部署需要选择；下图表达整体职责，并不表示每条行情或订单消息
都必须依次经过所有组件。

Backtrader 本仓负责策略引擎及 Feed/Store/Broker 接口；`BtApiFeed`、`BtApiStore` 和 `BtApiBroker` 是本仓的实盘连接适配器。交易所 SDK、交易所适配包及 Gateway/Execution/Risk/Monitor 服务宿主属于独立软件包或部署。

本仓还提供两个明确的服务接入：`ServiceReadProxy` 仅允许读取；
`ServiceExecutionSession` 需要显式选用，目前只支持普通 bar 模式。两者依赖兼容的
SDK 与部署配置；Backtrader 不会内嵌或启动外部服务宿主。详见
[只读代理指南](docs/source/developer-guide/optional-service-read-proxy.md)和
[执行会话指南](docs/source/developer-guide/optional-service-execution-session.md)。

[交易系统架构](docs/TRADING_SYSTEM_ARCHITECTURE.md)文档区分当前能力与规划方向；
规划项目不等于已实现或已启用功能。

```text
Backtrader (BtApiFeed / BtApiStore / BtApiBroker)
    → [bt_api_gateway]
        └─ [bt_api_transport_zmq：基于 pyzmq 的传输层]
    → [bt_api_execution]
    → [bt_api_risk]
    → [bt_api_monitor]
    → bt_api_py → bt_api_base
    → bt_api_ctp | bt_api_ib_web | bt_api_mt5 | bt_api_okx | bt_api_binance | ...
```

**对应 GitHub 仓库：**
[`backtrader`](https://github.com/cloudQuant/backtrader) →
[`bt_api_gateway`](https://github.com/cloudQuant/bt_api_gateway)
（传输层：[`bt_api_transport_zmq`](https://github.com/cloudQuant/bt_api_transport_zmq)）→
[`bt_api_execution`](https://github.com/cloudQuant/bt_api_execution) →
[`bt_api_risk`](https://github.com/cloudQuant/bt_api_risk) →
[`bt_api_monitor`](https://github.com/cloudQuant/bt_api_monitor) →
[`bt_api_py`](https://github.com/cloudQuant/bt_api_py) →
[`bt_api_base`](https://github.com/cloudQuant/bt_api_base) →
[`bt_api_ctp`](https://github.com/cloudQuant/bt_api_ctp) |
[`bt_api_ib_web`](https://github.com/cloudQuant/bt_api_ib_web) |
[`bt_api_mt5`](https://github.com/cloudQuant/bt_api_mt5) |
[`bt_api_okx`](https://github.com/cloudQuant/bt_api_okx) |
[`bt_api_binance`](https://github.com/cloudQuant/bt_api_binance)。

**其他交易所仓库：**
[`bt_api_bitget`](https://github.com/cloudQuant/bt_api_bitget) ·
[`bt_api_bybit`](https://github.com/cloudQuant/bt_api_bybit) ·
[`bt_api_coinbase`](https://github.com/cloudQuant/bt_api_coinbase) ·
[`bt_api_dydx`](https://github.com/cloudQuant/bt_api_dydx) ·
[`bt_api_gateio`](https://github.com/cloudQuant/bt_api_gateio) ·
[`bt_api_htx`](https://github.com/cloudQuant/bt_api_htx) ·
[`bt_api_hyperliquid`](https://github.com/cloudQuant/bt_api_hyperliquid) ·
[`bt_api_kraken`](https://github.com/cloudQuant/bt_api_kraken) ·
[`bt_api_mexc`](https://github.com/cloudQuant/bt_api_mexc)。

- **网关与传输层**：`bt_api_gateway` 可转发行情和账户信息；
  `bt_api_transport_zmq` 使用 `pyzmq` 完成转发，后续可接入其他中间件。
  不选择网关时，SDK 经交易所适配层直连交易所。
- **集中执行与风控**：选择 `bt_api_execution` 时，订单和撤单可交由它集中执行；
  选择 `bt_api_risk` 时，新单经过其风控准入。Gateway 模式下，策略主动撤单由 SDK
  直接发给 Gateway，不等待 Risk 决策。
- **监控**：`bt_api_monitor` 观察账户、策略、订单和撤单状态；它消费状态与事件，
  并非订单必须经过的串行转发节点。
- **交易所接口**：`bt_api_py` 提供统一交易所接口，`bt_api_base` 提供共用的
  交易所基础架构，各 `bt_api_*` 交易所包负责相应交易所的具体连接。

行情与账户信息向 Backtrader 的 Feed/Store 回传，下单与撤单向所选交易所适配层
传递。这是可组合的架构说明，不代表所有可选链路均已部署或取得实盘交易验收；
其中 CTP 实盘写入仍处于关闭状态。

---

## 🧪 测试

仓库自带 **3,200+ 个测试**，覆盖单元、功能、集成和性能四个层级。仅
`tests/functional/strategies/` 这一目录就有 **1,271 个内联回归测试**，分布在
22 个策略类别下（趋势跟踪、均值回归、资产配置、机器学习、期权、配对交易等）。

完整测试集合包含可选 SDK 的集成模块，运行以下测试档位前需要安装开发依赖和固定 SDK 测试组合：

```bash
python -m pip install -e ".[dev]" -r requirements-ci-sdk.txt
```

固定候选须能从已批准的包源获取；缺失时安装会失败，不能以本机相邻 SDK checkout 代替发行安装证据。
核心/回测消费者仍可只安装基础包，无须 SDK；独立的核心兼容性 CI 保留这项验证。

### 分级测试（快速 / 慢速 / 全量）

策略回归套件很大（全量约 10 分钟），因此按单测文件的实测耗时做了分级：最快的
~35% 策略测试留在快速档，其余最慢的 ~65% 自动标记为 `slow`（**不改任何测试文件**
——拆分由 `conftest.py` 读取已提交的耗时数据动态完成）。

```bash
# 快速开发回路：全部非策略测试 + 最快 ~35% 的策略测试。
# 最适合「改完代码看有没有引入 bug」的日常迭代。
make test-fast            # pytest tests -m "not slow and not performance" --timeout=300 -n 4 -q

# 慢速档：test-fast 跳过的那最慢 ~65% 策略测试。
make test-slow            # pytest tests -m slow --timeout=300 -n 4 -q

# 只跑策略回归（全部 1,271 个策略测试）。
make test-strategies      # pytest tests/functional/strategies --timeout=300 -n 4 -q

# 全量 —— 功能测试后串行运行性能门禁。
make test-all             # pytest tests -m "not performance" --timeout=300 -n 4 -q
```

`test-fast` 完成功能测试后，还会串行运行 `test-performance`（`-n 0`）性能门禁。

这些 Makefile 目标默认使用四个 xdist worker，并给每个测试设置 300 秒 watchdog。
设置 `BT_TEST_WORKERS=0` 可串行运行，也可设置其他 worker 数；`BT_TEST_TIMEOUT`
可调整单测时限。耗时刷新脚本沿用相同 worker 和单测时限，并额外限制总进程为
两小时。timeout 参数由开发依赖 `pytest-timeout` 提供。

```bash
BT_TEST_WORKERS=0 make test-strategies
BT_TEST_WORKERS=8 BT_TEST_TIMEOUT=600 make test-fast
```

用环境变量 `BT_SLOW_PERCENTILE` 调节快速档里保留多少策略测试（默认 `35`，即保留
最快 35%）：

```bash
# 更严格、压进 3 分钟内 —— 只保留最快 ~25% 的策略测试
BT_SLOW_PERCENTILE=25 make test-fast

# 覆盖更全 —— 保留最快 ~50%
BT_SLOW_PERCENTILE=50 make test-fast
```

增删策略测试后刷新耗时数据：

```bash
python scripts/refresh_strategy_durations.py
```

`--from-log` 仅接受包含策略耗时行且带成功汇总的完整 pytest 控制台日志；失败或截断日志
不会覆盖现有耗时文件。

### 直接运行全部测试

```bash
pytest tests -n 8

# 封装脚本统一放在 scripts/ 下
bash scripts/run_tests.sh -n 8
scripts\run_tests.bat -n 8
```

### 辅助脚本

根目录安装和测试封装脚本已统一整理到 `scripts/`。从仓库根目录使用：

```bash
bash scripts/install_unix.sh
scripts\install_win.bat
bash scripts/run_tests.sh
scripts\run_tests.bat
```

`mypy-report.txt` 是 CI 在 mypy 门禁中临时生成的报告文件，不需要提交到仓库；
GitHub Actions 每次 lint job 都会重新生成它。

### 只运行某一类

```bash
# 只跑策略套件（1,271 个测试，`dev` 约 4 分钟，`master` 约 7 分钟）
pytest tests/functional/strategies -n 8

# 跑单个策略文件
pytest tests/functional/strategies/others/test_0019_pattern_detection.py

# 显式只跑慢速 / 快速档
pytest tests -m slow -n 8
pytest tests -m "not slow" -n 8
```

### 选择测试目标：本地代码 vs 已安装包

从仓库根目录运行 pytest 时，`import backtrader` 默认解析到本地仓库副本（与
`conftest.py` 同级的 `backtrader/` 目录）。开发期间这是你想要的行为。

如果你额外用 `pip install backtrader` 装过其他版本（比如稳定版或旧版本），可以
临时把测试切到已安装的那一份：

```bash
# 默认 —— 使用本地仓库代码（开发常用）
pytest tests/functional/strategies -n 8

# 通过环境变量切到 site-packages 安装的副本
BACKTRADER_USE_INSTALLED=1 pytest tests/functional/strategies -n 8

# 或通过命令行参数
pytest tests/functional/strategies -n 8 --use-installed-backtrader
```

每次启动 pytest 都会在 session header 中打印当前生效的 `backtrader.__file__`，
方便确认本次跑的到底是哪一份。该开关在 `pytest-xdist` 并行模式下同样生效。

### 测试数据

测试夹具放在 `tests/datas/` 下。MT5 格式的日线 CSV 在
`tests/datas/mt5_1d_data/`，覆盖了内联回归套件引用的所有标的（XAUUSD、
XAGUSD、IVV、IEF、GLD、IWM 等）。

---

## 仓库维护说明

- 唯一的变更日志文件是 [`CHANGELOG.md`](CHANGELOG.md)。历史上的
  `ChangeLog.md` 和版本专用根目录 changelog 已合并。
- `mypy-report.txt` 等生成报告已加入忽略规则，不应提交。
- `.windsurf/workflows` 和过期的 `.kiro/steering` 不再作为跟踪的项目指导文件。
- 安装、测试等辅助入口统一放在 `scripts/`，不要重新引入根目录重复脚本。

---

## 🤝 贡献指南

我们欢迎所有有助于提升代码质量、修复 bug 和增强性能的贡献。

### 🐛 报告指标差异

如果您发现 `dev` 分支与 `master` 分支在相同策略下产生不同结果，这很可能表明
存在指标计算 bug。请帮助我们修复。

### 📝 Pull Request 提交规范

#### 1. 创建测试用例

添加一个新的测试用例，要求：

- ✅ 在 **master** 和 **dev** 分支上都能通过
- ✅ 能够演示 bug 或验证修复
- ✅ 包含清晰的断言和预期值

#### 2. 运行代码质量检查

```bash
# 方式 1：运行完整优化脚本（推荐）
bash scripts/optimize_code.sh

# 方式 2：手动运行测试
pytest tests -n 4
```

两个命令都必须无错误通过。

#### 3. 验证所有测试通过

```bash
pytest tests -n 4 -v
```

预期输出：3,200+ 个测试全部通过。

#### 4. 提交 PR

1. Fork 本仓库
2. 创建功能分支：`git checkout -b fix/indicator-name`
3. 提交更改：`git commit -m "fix: 修正 YourIndicator 的计算"`
4. 推送到您的 fork：`git push origin fix/indicator-name`
5. 创建 Pull Request，包含：
   - 问题的清晰描述
   - 测试用例的引用
   - 修复方案的说明

### 🎯 贡献方向

我们特别欢迎以下方面的贡献：

- 🐛 **Bug 修复**：指标计算错误、边界情况处理
- ✅ **测试覆盖**：为现有指标添加更多测试用例
- 📊 **性能优化**：进一步的优化机会
- 📚 **文档完善**：改进示例和教程
- 🔧 **功能扩展**：新指标、分析器或数据源

### 💡 最佳实践

- 编写清晰、自文档化的代码
- 为所有公共方法添加文档字符串
- 遵循现有代码风格（由 `ruff` 和 `black` 强制执行）
- 保持更改集中和原子化
- 添加功能时更新文档

---

## ❓ 常见问题

### Q1：如何设置滑点？

```python
cerebro.broker.set_slippage_fixed(0.01)  # 固定滑点
cerebro.broker.set_slippage_perc(0.001)  # 百分比滑点
```

### Q2：如何限制单笔交易数量？

```python
class FixedSizer(bt.Sizer):
    params = (('stake', 100),)

    def _getsizing(self, comminfo, cash, data, isbuy):
        return self.params.stake


cerebro.addsizer(FixedSizer, stake=100)
```

### Q3：如何获取所有交易记录？

```python
cerebro.addanalyzer(bt.analyzers.Transactions, _name='txn')
results = cerebro.run()
transactions = results[0].analyzers.txn.get_analysis()
```

### Q4：回测速度慢怎么办？

```python
cerebro.run(runonce=True)  # 使用向量化模式（默认）
cerebro.run(maxcpus=4)     # 参数优化时使用多进程
```

---

## ⚠️ 免责声明与使用风险（审阅草案）

算法交易可能造成损失；历史业绩及回测结果不预示未来表现，实盘前建议独立核验并测试。
拟议的[免责声明与使用风险](DISCLAIMER.md)尚未生效；审阅状态和适用范围见[许可审阅说明](LICENSE-REVIEW.md)。
本项目继续适用 [GPLv3](LICENSE)，原有 GPL 保证及责任条款、现存版权声明和第三方许可权利保持；草案不增加使用条件。

---

## 📞 联系方式

- **GitHub**: <https://github.com/cloudQuant/backtrader>
- **Gitee**: <https://gitee.com/yunjinqi/backtrader>
- **作者博客**: <https://yunjinqi.blog.csdn.net/>
- **在线文档 (EN)**: <https://backtrader.readthedocs.io/en/latest/>
- **在线文档 (ZH)**: <https://backtrader-zh.readthedocs.io/zh-cn/latest/>
- **GitHub Pages**: <https://cloudquant.github.io/backtrader/>

---

<div align="center">

**如果本项目对您有帮助，请点个 ⭐ Star 支持我们！**

Made with ❤️ by CloudQuant

</div>
