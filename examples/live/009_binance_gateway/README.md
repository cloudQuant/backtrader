# 009_binance_gateway — Binance 模拟交易网关 10 策略实盘矩阵

本目录提供 10 个全部直接继承 `bt.Strategy`（无任何自定义策略基类）的 Binance 模拟盘实盘策略，通过 L3 `bt_api_gateway + bt_api_risk + bt_api_execution + bt_api_monitor + bt_api_runtime` 全栈运行，并严格归属于独立工作区 `binance-demo-workspace`（`Binance 模拟交易工作区`）：

1. `hf_arb_binance_okx_btc_gateway`：Binance + OKX 跨交易所高频套利（`ticks`，`BTC-USDT`）
2. `mf_arb_1m_binance_okx_eth_gateway`：Binance + OKX 跨交易所 1m + 盘中 `notify_tick` 中频套利（`ETH-USDT`）
3. `lf_arb_5m_binance_okx_btc_eth_gateway`：Binance + OKX 跨交易所 5m 结构性基差与资费差低频套利（`BTC-USDT`、`ETH-USDT`）
4. `funding_arb_spot_perp_btc_gateway`：Binance 现货 + 永续合约期现资费套利（`BINANCE___SWAP` + `BINANCE___SPOT`，`BTC-USDT`）
5. `funding_arb_multi_perp_carry_gateway`：Binance 多永续合约品种间截面资费套利（`BTC-USDT`、`ETH-USDT`、`SOL-USDT`）
6. `hf_mm_binance_btc_gateway`：高频 OBI + Avellaneda-Stoikov 被动 `post_only` 做市（`ticks`，`BTC-USDT`）
7. `trend_1m_btc_supertrend_adx_gateway`：1m SuperTrend + ADX 趋势跟踪（`BTC-USDT`）
8. `trend_1m_sol_ema_atr_breakout_gateway`：1m 三均线 + ATR 波动率通道趋势突破（`SOL-USDT`）
9. `meanrev_1m_eth_rsi_bb_gateway`：1m Bollinger + RSI 极值衰竭均值回归（`ETH-USDT`）
10. `mixbroker_1m_btc_eth_leadlag_gateway`：1m MixBroker BTC 领涨传导 ETH 盘中回踩执行策略（`BTC-USDT`、`ETH-USDT`）
