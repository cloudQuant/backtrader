# 迭代 77：run_control 拆分实施与验收

状态：**本轮整体开发完成；源码与本地安装包验收通过，待用户签收**。用户要求先完成整体开发，随后统一验收。本轮基于 Backtrader `96e48ffa4`、Runtime `7ab7e11`、SDK `56c11647` 继续开发；上一轮结果不作为本轮候选通过证明。

## 1. 用户决定与职责

用户明确授权将 `backtrader/run_control` 拆到 Cerebro、bt_api_runtime 和 Broker，删除旧目录，同步调用方、测试和文档。此前已允许破坏式 API/MRO 重构，不保留旧导入兼容层。

| 部分 | 唯一 owner / 公开入口 | 语义 |
|---|---|---|
| 运行与停止 | `Cerebro.request_stop()` / `create_stop_request()` / `is_running()`，实现归 `_cerebro/lifecycle.py` | 空闲时请求锁存至下一 scope，运行中重复请求合并；scope 开启时消费一次。`create_stop_request()` 绑定当前或下一 scope，过期回调不得影响后续运行。原 `runstop()` 空闲忽略不变。 |
| Broker 快照 | `backtrader.brokers.btapibroker.run_status.get_run_facts(broker)` | Direct/Gateway 只读四字段 Mapping；争用、缺失或读取异常保持 UNKNOWN，不执行 RPC/SQLite。 |
| 停止参数 | 同模块 `get_run_stop_parameters(broker)` | 五个纯参数供 Runtime 计算保守预算，不把配置当作外部时限证明。 |
| Feed 投影 | 同模块 `get_run_data_state(feeds, overrides=None)` | 读取框架 Feed 资格，产出索引与有限状态列表。 |
| 通用运行保障 | `bt_api_runtime.run_control` | RunStatusWriter、RunFacts、RunConclusion、保守预算、信号接收、停止文件与进程身份。显式在策略进程运行。 |

依赖保持 Runtime → BT 公共端口。Writer 通过 `facts_provider`、`data_state_provider` 与 `stop_budget` 消费纯数据，不接收 Broker/Feed 对象。基础回测与 Direct 不自动导入 Runtime；已选择运行保障的 22 个示例模板显式要求 Runtime，缺包不能静默降级。

Cerebro 仍是唯一引擎调度器。信号控制不负责强制杀进程或关闭交易资源。一个 TerminateStop context 在进入时通过公开 factory 绑定一轮运行，延迟投递不可作用于后续轮次。顺序优化响应停止后不再启动后续参数组；多进程优化已提交的 Pool 任务不会由本地停止位取消，停止位也不跨 worker 传播。这是已知能力限制，不以当前进程的请求成功声称跨进程中断完成。

## 2. 持久状态与部署约束

- 沿用 `state/run_status.json`、`last_run.json`、`last_run_details.json`、独立 `run_status_writer.lock` 及停止请求文件 schema。严格十二字段最终摘要和 UNKNOWN/非零退出码保持。
- 运行保障属于 Runtime 包不意味着由监督进程写策略文件。策略进程只写自身运行状态；supervisor 的 `RuntimeWriteGuard` 继续禁止写策略 `state/` 和运行锁。
- 信号处理只发布请求，普通线程调用公开停止端口；SIGINT 仍按 KeyboardInterrupt 路径。信号可能合并，记录时间为处理线程观察时间，不伪称精确 OS 到达时间。
- 只使用公开源码、模板和合成临时目录；未迁移实际策略状态、释放 retained host、调用真实账户或推送远端。

## 3. 任务卡

| 任务 | 范围 | 开发状态 | 统一验收 |
|---|---|---|---|
| I77-13f-1 | Cerebro 停止请求、scope/序列化、重复 run | 已实现 | BT/策略及安装包回归通过 |
| I77-13f-2 | Broker 事实、参数、Feed 公开投影 | 已实现 | BT/策略及安装包回归通过 |
| I77-13f-3 | Runtime writer、进程身份、锁、信号、停止文件 | 已实现并关闭复核问题 | Runtime 725 passed / 1 skipped；PACKAGE 补齐发行检查 |
| I77-13f-4 | 22 模板、测试、工具、跨仓调用迁移并删除旧目录 | 完成，旧目录已删除 | BT、SDK、Runtime 与安装包检查通过 |
| I77-13f-5 | 文档与候选元数据 | BT 2.1.0 / Runtime 0.3.0；下限 BT>=2.1.0,<3 | wheel/sdist、依赖解析与隔离安装通过 |

BT 2.0.0 / Runtime 0.2.0 为本轮前的本地未发布候选。本轮不承诺与其 Python API 混装兼容；状态文件仍按原 schema 验证。Contracts 0.2.0 不变。

## 4. 统一验收范围

全部开发结束后固定候选，再执行：

1. 旧目录退役、活动源码调用方、默认/LIGHT 导入以及基础回测无 Runtime 检查。
2. Cerebro 提前请求、运行中并发请求、重复运行、无数据、异常初始化、pickle；因修改引擎生命周期，运行策略回归。
3. Direct/Gateway 事实、UNKNOWN/锁争用、Feed 状态；状态文件 writer→现有 reader、双 writer/跨进程竞争、写入失败与线程未退出锁保留。
4. 实际进程 SIGTERM 与停止文件、处理器恢复、退出排空；Runtime 全套及相关 SDK 跨仓用例。
5. 新 wheel 正常依赖求解、无源码回退的安装包行为、版本边界与旧模块不可导入。所有测试记录模块来源。

证据区分 UNIT/FAKE/PACKAGE 与 SIMNOW。Windows ACL/PowerShell 5.1、最低 Python 平台矩阵及 SimNow 第一套 30001/30011 尚无本轮结果，不能标记通过。前轮 SDK 两项财务夹具在创建 BT 对象前的 `CAPABILITY_PLAN_MISMATCH` 保留为已知外部缺口，不能将其描述为本轮已修复或已证实历史问题。

## 5. 结果与候选指纹

首轮复核发现并进入修复闭环：

| 问题 | 修复要求 | 证据状态 |
|---|---|---|
| Windows 文件被短暂占用时的重试丢失 | 原子替换仅在显式 writer / Windows / PermissionError 条件下最多尝试 10 次；supervisor 默认行为不变 | 故障注入通过；真实 Windows NOT_RUN |
| 信号异步投递跨运行轮次 | Cerebro 生成绑定 scope 的停止回调，Runtime 入场时捕获；过期投递不得设置下一次 pending | 确定性 barrier 回归及独立复现通过 |
| 顺序优化仍启动后续参数组 | 参数组开始前检查停止位；公开说明多进程 Pool 限制 | 离线真实引擎回归及独立复现通过 |
| 首次数据状态读取失败误发空集 | 未成功观测时不发布正常空心跳；已知索引失败为 UNKNOWN，确证空集才可为空 | 初次失败、恢复、空集与最终退出用例通过 |

修复前源码回归和制品只作开发记录，最终结果在本节另行填写。


### 5.1 最终候选结果（持续汇总）

| 验证 | 结果 | 证据 |
|---|---|---|
| Runtime 全套源码 | 725 passed、1 skipped；跳过为安装包专用测试，另在 PACKAGE 执行 | `/tmp/iter77-run-control-runtime-final.xml` |
| SDK 相关七文件 | 66 passed、1 Windows 平台 skipped | `/tmp/iter77-run-control-sdk-final.xml` |
| BT 产品 Ruff | PASS | `/tmp/iter77-run-control-ruff-final.log` |
| BT mypy | 26 errors / 10 files；与本轮前基线诊断完全相同，无新增 | `/tmp/iter77-run-control-mypy-final.log` |
| 中文文档编码 | 10 份严格 UTF-8 BOM，无替换符；PowerShell 5.1 NOT_RUN | 本轮编码检查 |
| 独立复核 | 四项问题闭合；真实 barrier / 顺序优化合成复现通过 | 本文件 §5 问题表及定向测试 |
| BT 源码（不含完整策略目录） | 5128 passed、7 skipped | `/tmp/iter77-run-control-fast-final.xml` |
| 完整策略 | 1278 passed | `/tmp/iter77-run-control-strategies-final.xml` |
| 隔离安装包 core 默认 / LIGHT | 各 16 passed | `installed-core-default.xml` / `installed-core-light.xml` |
| 隔离安装包 SDK 默认 / LIGHT | 各 106 passed | `installed-sdk-default.xml` / `installed-sdk-light.xml` |
| 四组安装探针、pip check、sdist 回建 | PASS；BT 764、Runtime 45 个 wheel 成员内容相同 | `/tmp/i77-final-sealed-MONusT` |

修复前的首轮 BT 检查为 5110 passed、7 skipped、1 failed：新 Runtime factory 与已经加载的旧 fake 在并行修复期间不一致；不作最终候选通过证据。首轮策略回归在 271 passed 时主动中止，待新引擎候选重跑。SDK 首轮两项在子进程夹具 8 秒等待处超时（64 passed、1 skipped、2 errors），相同七文件随后低负载重跑为上表结果，未放宽时间或业务断言。


BT 的 7 个跳过项为 6 个 Windows 专用合同和 1 个既有 `abs()` 指标链 runonce 递归问题；本轮未将其改成通过。完整策略另行运行，避免将快层数量与策略层重复累计。最后两处 Black 格式调整（Cerebro lifecycle 与 Runtime persistence）经 AST 等价核对，格式后源码用于最终制品。


### 5.2 制品与范围

[机器可读验收摘要](run_control-验收摘要-2026-11-30.json)、[源码哈希](迁移基线/run_control-候选源码哈希-2026-11-30.json) 和[制品哈希](迁移基线/run_control-候选制品哈希-2026-11-30.json) 固定本轮候选。manifest 的 HEAD 是构建时父提交，实际产品按逐文件哈希核对。最后移除 Runtime 一项未使用标准库导入，仅影响模块导入清单；源码回归行为无变化，最终新 wheel 已重建并通过安装包回归。

安装包测试首轮因测试副本漏复制本地 fixture 出现 1 failed，补齐测试副本后 SDK 两模式各 106 passed；未改产品或放宽断言。产品来源均在隔离 venv，核心环境没有 Runtime/Contracts/SDK。示例与测试沿既有分发规则不进入 sdist；其源码调用已另作验证。

源码与本地发行结论不代表 Windows、最低 Python 平台矩阵或 SimNow 已验收。用户后续已授权实施[策略状态迁移 Runtime 方案](策略状态迁移Runtime方案.md)，该阶段将再次改变状态 owner；本轮旧候选结果保留，不自动计为后续候选通过。

本轮本地提交：Backtrader `dbed8289b`、Runtime `278d2cc`、SDK 调用方 `1877b397`，均在各自现有 `dev`，未推送。后续策略状态迁移以这些检查点为基线。
