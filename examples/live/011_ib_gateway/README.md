# 011_ib_gateway — Interactive Brokers (盈透) 多资产模拟交易 10 策略矩阵

本目录包含 10 个面向盈透证券 `IB_WEB___STK`（美股与 ETF）、`IB_WEB___FUT`（CME 微型股指期货 `MES`/`MNQ`）与 `IB_WEB___CASH`（IDEALPRO 现货外汇）的多资产模拟交易实盘策略，全部直接继承 `bt.Strategy`（无任何自定义策略基类），统一隔离在独立工作区 `ib-demo-workspace`（`IB 盈透多资产模拟工作区`）运行：

1. `hf_mm_ib_spy_obi_gateway`：`SPY` 高频 NBBO 盘口失衡微价格 + Avellaneda-Stoikov 被动做市策略（`ticks`）
2. `hf_arb_ib_spy_mes_index_basis_gateway`：`SPY`（50 股）与 CME `MES` 微型标普期货（1 手）高频期现基差套利策略（`ticks`）
3. `mf_arb_1m_qqq_mnq_tech_basis_gateway`：`QQQ`（82 股）与 CME `MNQ` 微型纳指期货（1 手）中频期现基差收敛套利策略（`1m` + `notify_tick`）
4. `statarb_1m_nvda_msft_coint_gateway`：`NVDA` / `MSFT` 美股科技龙头滚动 OLS 协整配对统计套利策略（`1m`）
5. `macro_5m_spy_tlt_gld_risk_parity_gateway`：`SPY` / `TLT` / `GLD` 股债金多资产波动率倒数风险平价与动量轮动策略（`5m`）
6. `trend_1m_nvda_supertrend_adx_gateway`：`NVDA` 1 分钟 SuperTrend + ADX 趋势跟踪策略（`1m`）
7. `trend_1m_mes_orb_vwap_gateway`：CME `MES` 微型标普期货 1 分钟区间突破 + VWAP 趋势策略（`1m`）
8. `meanrev_1m_aapl_rsi_bollinger_gateway`：`AAPL` 1 分钟布林带 + RSI 均值回归策略（`1m`）
9. `fx_1m_ib_eurusd_usdjpy_carry_trend_gateway`：IDEALPRO `EUR.USD` / `USD.JPY` 双币种利差与动量策略（`1m`）
10. `mixbroker_1m_mnq_nvda_leadlag_gateway`：CME `MNQ` 纳指期货领涨滞涨信号传导 `NVDA` 盘中执行策略（`1m` + `notify_tick`）
