# 010_mt5_gateway — MT5 外汇与 CFD 模拟交易 10 策略矩阵

本目录包含 10 个面向 `MT5___FX`（G10 现货外汇）与 `MT5___CFD`（黄金/白银/美股指数 CFD）的模拟交易实盘策略，全部直接继承 `bt.Strategy`（无任何自定义策略基类），统一隔离在独立工作区 `mt5-demo-workspace`（`MT5 外汇与CFD模拟工作区`）运行：

1. `hf_mm_mt5_eurusd_gateway`：`EURUSD` 高频盘口失衡微价格 + Avellaneda-Stoikov 被动做市策略（`ticks`）
2. `hf_tri_arb_mt5_eur_gbp_usd_gateway`：`EURUSD` / `GBPUSD` / `EURGBP` 外汇三角平价高频套利策略（`ticks`）
3. `cross_arb_1m_xau_xag_mint_ratio_gateway`：`XAUUSD` / `XAGUSD` 金银比滚动 Z-Score 统计套利策略（`1m` + `notify_tick`）
4. `carry_1m_fx_g10_swap_yield_gateway`：`USDJPY` / `EURUSD` / `AUDUSD` G10 隔夜利息差（Swap Carry）+ 动量过滤策略（`1m`）
5. `trend_1m_eurusd_ema_adx_gateway`：`EURUSD` 1 分钟三均线（8/21/55）+ ADX 趋势跟踪策略（`1m`）
6. `trend_1m_xauusd_supertrend_atr_gateway`：`XAUUSD` 现货黄金 1 分钟 SuperTrend + ATR 突破趋势策略（`1m`）
7. `trend_1m_us500_donchian_breakout_gateway`：`US500` 标普 500 CFD 1 分钟唐奇安通道突破策略（`1m`）
8. `meanrev_1m_gbpusd_bollinger_rsi_gateway`：`GBPUSD` 1 分钟布林带 + RSI 均值回归策略（`1m`）
9. `meanrev_1m_usdjpy_vwap_zscore_gateway`：`USDJPY` 1 分钟滚动 VWAP 偏离 Z-Score 均值回归策略（`1m`）
10. `mixbroker_1m_fx_cfd_macro_basket_gateway`：`MT5___FX` + `MT5___CFD` 跨路由宏观风险偏好传导盘中执行策略（`1m` + `notify_tick`）
