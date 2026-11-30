# 迭代 78 · contrib 指标策略差异隔离证据

本证据用于解释开发期七个策略回归变化，不是整期验收。隔离对照将同一工作树快照的 `backtrader/` 原样复制；每个旧候选只将相关单个指标文件替换为 `0dbf0f86b` 版本，并核对其余文件哈希全部一致。对照基于 HEAD `715cea73d14486fe3ee8565ca0b0ad4212c65335` 时的含未提交改动的源码快照，不等同该提交或最终候选。完整源码文件逐个 SHA-256 存于 `manifest.json`；修正 RDP 额外预热后快照见 `fixed-rdp-manifest.json`。不复制源码或输入数据。

`comparison-summary.json` 记录每个策略和输入的 SHA-256、指标新旧文件哈希、期末指标、首个轨迹差异和独立计算；`runs/` 为逐 bar、订单与交易轨迹及运行日志。所用数据 `tests/datas/XAUUSD_M15.csv` 的 SHA-256 为 `d364dea806a6ef634277184d1edc71fb90216fadacf673f70ea9706c55a1f51f`。比较脚本从原始策略文件导入策略，在指标采集代码中单独移除测试断言以收集完整数据；这不是 pytest 通过证据。策略文件 SHA 是迁移断言之前的版本，实际交易逻辑未修改。

| 策略 | 因果结论 |
|---|---|
| Kwan RDP | 首轮多加的 prenext 预热导致 CLOSE 默认策略偏移，已移除。修正版本与旧指标逐 bar 一致，原策略真实 pytest 通过；保留非 CLOSE 历史价格修复。 |
| Kwan CCC | 完整历史采样和预热使第一个可计算值由伪零变为 266.51546712549083，独立 ADL/CCI/momentum/JJMA 计算一致。 |
| BrainTrend2 + 双 LWMA | 指标在预热阶段采样；首个趋势状态独立结果为 3，双 LWMA 示例 4213.341989795918，均与实际一致。 |
| LSMA | 改为拟合窗口当前端点；真实输入独立计算角度 -84704.6153846236，与实际一致。 |
| BrakeExp / BrakeMA / BrakeParb | 由下行翻上行时输出 buy，反向输出 sell；真实行情趋势与箭头核对一致。 |

BrakeExp、BrakeMA 的总交易数 172 包括一个未平仓交易，策略已平仓数为 171。BrakeParb 的总交易数 7 包括最终 0.1 手多仓，已平仓 6 笔均为亏损；期末权益增加包含该未平仓的浮盈，不能视为六笔已平仓获利。对应订单、持仓和已平仓 PnL 见 `runs/new_brakeparb.json`。策略回归修改仅更新经主审批准的既有预期，保留原有绝对容差。

定向回归见 `contrib1-test-followup.log`（34 passed）和 `contrib1-strategies-followup.log`（7 passed）；禁用 pytest 插件自动加载导致 asyncio 配置项告警。这些是源码本地验证，不证明完整离线、构建、平台或 SimNow 验收。
