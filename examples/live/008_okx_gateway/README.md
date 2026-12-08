# 008_okx_gateway — OKX & Binance 模拟实盘 10 策略矩阵（独立工作区 `okx-demo-workspace`）

本目录参考 `007_ctp_gateway` L3 自治微服务架构（`Gateway + Risk + Execution + Monitor + Runtime + Web`），
实现 **10 个 24x7 加密货币永续合约模拟交易策略**，所有策略统一归属独立工作区
**`okx-demo-workspace`（OKX 模拟交易工作区）**，与 CTP 期货工作区（`runtime-default`）完全物理与逻辑隔离。

## 10 策略矩阵与约束对照

| 序号 | 策略目录 | 策略类型 | 路由 | 周期 | 交易品种 | 执行模式 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `hf_arb_okx_binance_btc_gateway` | 高频跨所套利 | `OKX___SWAP` + `BINANCE___SWAP` | `ticks` | `BTC-USDT` | 双路由对冲 Tick 执行 |
| 2 | `hf_mm_okx_eth_gateway` | 高频双边做市 (A-S 库存偏置) | `OKX___SWAP` | `ticks` | `ETH-USDT` | Post-Only 双边限价做市 |
| 3 | `trend_1m_btc_ema_adx_gateway` | 趋势跟踪 #1 (EMA + ADX + ATR) | `OKX___SWAP` | `1m` | `BTC-USDT` | 标准 1m Bar 执行 |
| 4 | `trend_1m_eth_donchian_gateway` | 趋势跟踪 #2 (Donchian 突破 + 量能) | `OKX___SWAP` | `1m` | `ETH-USDT` | 标准 1m Bar 执行 |
| 5 | `meanrev_1m_btc_bollinger_rsi_gateway` | 均值回归 #1 (Bollinger + RSI) | `OKX___SWAP` | `1m` | `BTC-USDT` | 标准 1m Bar 执行 |
| 6 | `meanrev_1m_eth_vwap_zscore_gateway` | 均值回归 #2 (滚动 VWAP Z-Score) | `OKX___SWAP` | `1m` | `ETH-USDT` | 标准 1m Bar 执行 |
| 7 | `statarb_1m_btc_eth_coint_gateway` | 中低频统计套利 (OLS 协整价差) | `OKX___SWAP` | `1m` | `BTC-USDT`, `ETH-USDT` | 双腿 Beta 中性 1m 执行 |
| 8 | `mixbroker_1m_btc_keltner_impulse_gateway` | `MixBroker` 中频 #1 (Keltner + Tick 挂单/止损) | `OKX___SWAP` | `1m` + `notify_tick` | `BTC-USDT` | 1m 信号 + Tick 盘中择时执行 |
| 9 | `mixbroker_1m_eth_macd_pullback_gateway` | `MixBroker` 中频 #2 (EMA/MACD + Tick 回调入场) | `OKX___SWAP` | `1m` + `notify_tick` | `ETH-USDT` | 1m 信号 + Tick 盘中限价/改单 |
| 10 | `mixbroker_1m_btc_eth_sol_basket_gateway` | `MixBroker` 中频 #3 (三币种截面动量多空篮子) | `OKX___SWAP` | `1m` + `notify_tick` | `BTC-USDT`, `ETH-USDT`, `SOL-USDT` | 1m 截面排序 + Tick 盘口执行 |

- **模拟交易围栏**：全部策略锁定 `environment: demo`（OKX V5 `x-simulated-trading: 1` / Binance Demo），严禁生产环境实盘写入。
- **周期约束**：除 2 个高频策略使用 `ticks` 周期外，其余 **8 个策略全部采用 1 分钟周期**（`timeframe: minutes, compression: 1`）。
- **品种覆盖率**：
  - `BTC-USDT` 参与 **6 个策略**（#1、#3、#5、#7、#8、#10，满足大于 3 个策略要求）；
  - `ETH-USDT` 参与 **6 个策略**（#2、#4、#6、#7、#9、#10，满足大于 3 个策略要求）。
