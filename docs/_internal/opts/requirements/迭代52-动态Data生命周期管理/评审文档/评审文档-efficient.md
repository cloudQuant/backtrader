# 迭代52《动态 Data 生命周期管理》迭代计划 — 评审文档

## 0. 评审对象、基线与范围

| 项 | 实测值 |
|---|---|
| 被评审文件 | [`迭代计划.md`](迭代计划.md)（v1.2，2026-12-09，457 行 / 83 KB，文档状态 `PLANNED`） |
| 计划声明核查基线 | `dev` @ `8cc8f14c7`（v1.1 基线 `dd33dd1d1`） |
| 评审时实际 `dev` HEAD | `301da2d53bc63e314085e20e6e7ad702ec284b98`（2026-12-09 00:12，`perf(trade-logger)`） |
| 计划文件 git 状态 | `M`（工作区已修改、未提交） |
| 评审输入范围 | 仅本迭代计划正文 + 其引用的源码/测试/构建配置（`backtrader/`、`tests/`、`Makefile`、`pyproject.toml`、`setup.py`、`scripts/iter28_m0_exports.py`） |
| 明确未阅读 | 同级及其他迭代目录下的任何评审、验收、交接文档（按用户约束） |
| 核查方法 | 对计划第 2 节及后续章节的 24 条源码断言逐条 Grep/Read 复核；复算第 9 节全部规模算术；对冻结门禁读取实际断言与基线 JSON 结构 |

## 1. 总体结论

**有条件通过（APPROVED WITH CHANGES）。**

这是一份少见地"以现状源码为锚、以可证伪门槛为出口"的计划：问题诊断基本准确，规模算术全部自洽，验收矩阵与实施轮次双向映射完整。它可以进入 **R0（合同与基线冻结）**。

但在下列 3 个 P0 关闭前，**不得进入 R1/R2 的代码归并**——三者都会在"实现按文档写、测试按文档跑"的情况下产生**假通过**或**门槛不可达**，属于合同级缺陷而非风格问题：

1. 回测期权模型（`BacktestOptionCommInfo`）以"不定义 `getpremiumvalue`"绕开 SDK 拦截，会连带失去权利金现金流与角色化费用的唯一落点。
2. 持仓字典以 `Data` 对象本身为键且全为 `defaultdict`，"清理零持仓键"在现有**读路径**下会被立即撤销，§9.2 的 `O(活跃持仓)` 与双层释放门槛按现文不可达。
3. 归档模式与仓库既有历史入口（`_ohistory` / `add_order_history` / `set_fund_history`）的关系，以及静态回测保留默认 `preload=True/runonce=True` 时调用 `configure_history_policy()` 的行为，均未定义，R0 的互斥矩阵缺一行。

## 2. 源码事实核查结果

判定口径：**成立** = 断言与实测源码一致；**收紧** = 方向正确但条件不完整或措辞会误导实现；**锚点失效** = 结论成立但所引行号指向别处。

| # | 计划断言（章节） | 实测证据 | 判定 |
|---|---|---|---|
| 1 | `Cerebro` 19 个 `ParameterDescriptor` 与 `cerebro_star` 被锁定（§2 行1） | `test_cerebro_iter28_compatibility.py:110-111`（`len(...) == 19` 且 `== baseline["descriptors"]`）、`:126`（`cerebro_star` 集合相等） | 成立（且比计划更严，见 P1-5） |
| 2 | 不新增描述符、改用显式配置方法即可兼容（§4.2） | 门禁 `for name, expected in baseline["cerebro_api"].items()` 只遍历基线内 103 个名字；实测 `add_live_bar_cohort` 不在基线中却仍是公开方法 | 成立（路径正确） |
| 3 | `_prepare_run` 遍历全部 Data 做 reset/start 并可能 preload（§2 行2） | `_cerebro/execution.py:338`、`:363 broker.start()`、`:367 feed.start()`、`:384 data.reset()`、`:389-390 if self._dopreload: data.preload()` | 成立 |
| 4 | `fromdate/todate` 在读记录之后过滤；CSV `start` 会打开文件（§2 行3） | `feed.py:1016 if dt < self.fromdate` / `:1021 if dt > self.todate`（循环内）；`feed.py:1343 CSVDataBase.start` → `self.f = open(self.p.dataname)` | 成立 |
| 5 | 单固定 Data 时 `data0_direct_load` / `_fast_simple_next` 短路（§2 行4） | `runnext.py:659-671` 判定、`:671-730` 短路主体、`:1191-1230` 二次分支；`strategy.py:2018-2027` 赋值、`:2037` 重绑 `_next` | 成立；**行号锚点失效** |
| 6 | 短路触发条件为"单固定 Data 且无固定指标"（§2 行4） | `strategy.py:2018-2027` 另要求 `not _lineaction_datas`、`not _has_strategy_next_lineactions`、`_skip_empty_notify`、`not _has_analyzers`、`not _has_observers` | 收紧（见 P2-2） |
| 7 | `BackBroker._execute` 对带 `getpremiumvalue` 的 CommInfo 无条件拒 `opened < 0`（§2 行6/§6.2） | 实际位置 `bbroker.py:1763`（`_execute`，起于 `:1688`）与 `:1988`（`_execute_dual_side`，起于 `:1932`）；`:697-705` 是 `_iter_dual_side_positions`，`:839-847` 是 `set_slippage_fixed`；该拦截在 `dd33dd1d1` **不存在**，由 `34fa71172` 引入 | 成立；**行号锚点失效 + 未标注为 v1.1 后新增** |
| 8 | Broker 持仓以 Data 为键，含 `long/short_positions`、`d_credit`（§2 行5） | `bbroker.py:644-645 _position_storage_key(data) → data`（**键即对象**）；`:376-377`、`:400-401`、`:439-444` 均为 `defaultdict` | 成立（引出 P0-2） |
| 9 | `comminfo` 按名称登记、估值遍历持仓字典（§2 行5） | `broker.py:88`、`:275-278`、`:327`；`bbroker.py:1009-1013`、`:1085-1089` | 成立 |
| 10 | `order.data` 代理 `p.data`；clone 浅拷贝共享参数/Feed/`exbits`（§2 行7） | `order.py:543 __getattr__`；`:406-413 clone = markpending() + copy(self)`；`:259 self.exbits = collections.deque()`（无界） | 成立 |
| 11 | `exbits` 的 `p1/p2` 是相对索引，裁剪会错位（§6.4.3） | `order.py:394 islice(self.exbits, self.p1, self.p2)`、`:403 self.p1, self.p2 = self.p2, len(self.exbits)` | 成立（`base_offset` 设计对症） |
| 12 | `_fee_correction_trades` / `_fee_corrections_applied` 由迭代 60 新增（§2 行8） | `strategy.py:3249-3252`、`:3274-3283`；`git log -S` → `d903eb881 feat: iteration 60 strategy-scoped consumers, notification outbox …` | 成立 |
| 13 | `TradeHistory` 事件引用 `Order`（§2 行8） | `trade.py:106-108 self.event.order = order`；`:268 self.history = []`、`:476 append`（普通无界 list） | 成立 |
| 14 | bracket/OCO 与 `_ocos` 数字映射累计、`Order.Close` 依赖后续 bar（§2 行9） | `bbroker.py:369-373`、`:437-456`、`:1450-1488`（`_bracketize`/`_ococheck`） | 成立 |
| 15 | `stdstats=True` 默认挂 `Broker/BuySell/Trades/DataTrades`（§2 行10） | `cerebro.py:430 default=True`；`execution.py:507-520` | 成立 |
| 16 | `getdatabyname` 经 `datasbyname`；已有日历基础设施（§2 行11） | `strategy.py` `getdatabyname`；`tradingcal.py TradingCalendarBase`；`futures/calendar.py ExchangeSessionCalendar` | 成立 |
| 17 | `CsvSink` 当前仍全量收集（§2 行12） | `research/sink.py:242 class CsvSink(MemorySink)`；`:125-133` 向 `list` 持续 `append` | 成立 |
| 18 | `_live_bar_cohort` / `_use_event_feed_run` / `channel` 模式各自独立（§2 行13、§3.2） | `cerebro.py:497-511`、`:553`、`:632`；`cerebro.py:813`；`_cerebro/channel.py:3-5`（"old `run(channel=…)` entry was retired in requirement 7"） | 成立 |
| 19 | `qbuffer` 会调用 `data.minbuffer()`（§2 行6/§6.1） | `linebuffer.py:559 qbuffer`、`:586 minbuffer` | 成立 |
| 20 | 允许显式使用受管 `LinesCoupler`（§6.1） | `lineiterator.py:2945 def LinesCoupler(...)`、`:3005` 别名 | 成立 |
| 21 | `OwnerContext.set_owner` / 作用域局部 `_stage2()`（§6.1） | `metabase.py:65/:104`；`lineiterator.py:1571` | 成立 |
| 22 | 全量文件型 `TradeLogger` 无有界上限（§3.2） | HEAD `301da2d53` 已引入 opt-in 轮转与有界留存：`trade_logger.py:328`、`:415-423`（`report_max_records` → `deque(maxlen=…)`，缺省 100）、`:1582-1594`（`max_file_bytes` → `RotatingFileHandler`） | 收紧（见 P1-2） |
| 23 | `black --line-length=100` / `mypy backtrader --config-file=pyproject.toml` / `test-strategies` 用 `BT_CONDA_PYTHON`（§10） | `Makefile:5`、`:28-29`、`:51`、`:54`、`:56-57`；`pyproject.toml:51-53`、`:71` | 成立 |
| 24 | 须确保新增子包纳入 `setup.py` / `pyproject.toml` 打包清单（§10） | `setup.py:17 find_packages(exclude=[…])`；`pyproject.toml:45-46 include = ["backtrader", "backtrader.*"]` | 成立但风险低于表述（见 P2-5） |

**规模算术复算（第 9 节，全部通过）**：B2 `2016-01-04..2025-12-31` 工作日 = **2,608** ✓；`2,500 × 40 = 100,000` 合约 ✓；`× 25 bar = 2,500,000` ✓；峰值并发 `40 × 25 = 1,000` ✓；尾部 `2,501–2,524` 恰为 25 根 bar，末批可完整收满 ✓；B3 `16 × 200 = 3,200`、`3,200 × 5 × 240 = 3,840,000` ✓；B4 `Q` 单 / `Q` 成交 / `3Q` 通知 / `Q/2` 闭合 Trade、费用 `Q × 0.01` ✓；B6 `10,000×3 + 10,000×2 = 50,000` ✓；§2 诊断 `200 原单 + 600 通知副本 = 800 个不同 Order` 与 §9.3 口径一致 ✓。

**AC ↔ 轮次映射**：AC52-01…34 全部落入 R0–R5，无孤儿 AC；反向 R0–R5 亦无未挂 AC 的轮次。仅 AC52-34 被 R4（小样本前置）与 R5（全量）拆分使用，建议在 R4 行注明"部分通过"不得计入 PASS。

## 3. P0 — 必须先修（阻断 R1/R2 归并）

### P0-1 `BacktestOptionCommInfo` 省略 `getpremiumvalue`，会连带删掉权利金与角色化费用的落点

§6.2 与 §3.1 的方案是"拟议 `BacktestOptionCommInfo` **不定义**触发 SDK 空头拦截的 `getpremiumvalue` 钩子，而是通过显式参数固定乘数、买方权利金支出、卖方权利金收入 + 保证金占用"。

实测：`getpremiumvalue` **只在 `OptionPremiumCommInfo` 上定义**（`commissions/option_premium.py:467`，`CommInfoBase` 无此方法），而 `BackBroker` 把它当作"这是权利金期权"的**类型标记**使用，共 4 处、覆盖两条撮合路径：

| 位置 | 用途 |
|---|---|
| `bbroker.py:1763`（`_execute`）/ `:1988`（`_execute_dual_side`） | `opened < 0` 拒空头开仓 |
| `bbroker.py:1782` / `:2002` | 平仓现金改用 `comminfo.getoperationcost(closed, pprice_orig, role="close")`，即**角色化成本切片**（配合 `_close_commission_role(order.info.offset)`） |

后果链：新类不定义该钩子 ⇒ 第 2 类分支自动退化为无 `role` 的 `getoperationcost(closed, pprice_orig)` ⇒ 开/平手续费角色化与"卖方收取权利金"在 `_execute` 内**没有任何注入点**（`getoperationcost/getvaluesize/get_leverage/stocklike` 均不产生权利金现金流）。此时若仍按 AC52-14 验收，可能出现"空头开仓成功、持仓与结算账目自洽，但现金与净损益错误"的**假通过**——而 AC52-14 现有措辞（"独立账本验证多空（含空头保证金占用与释放）、乘数、费用"）恰好无法区分，因为参考账本与新模型可能共用同一处错误假设。

要求（R0 冻结前完成）：

1. 在 §6.2 明确写出权利金现金流与角色化费用的**具体生效函数**（自选其一：(a) `BacktestOptionCommInfo` 保留 `getpremiumvalue` 但**不**保留被拦截语义——需说明如何在不改 `OptionPremiumCommInfo` 的前提下让 `:1763` 分支不触发；(b) 重载 `getoperationcost/getvaluesize/profitandloss` 并在 Broker 内新增显式分支；(c) 由独立结算处理器在 `_execute` 之外记账，并明确 `_execute` 期间现金/保证金账面处于何种可观测中间态）。
2. AC52-14 增补**负例**：故意让权利金/保证金只走一条路径，验证独立账本能检出（当前写法无法证伪）。
3. 明确 `role="close"` / `order.info.offset` 语义在新模型下的保留或替代；§6.4.2 已要求持久化 `position_side/offset`，两处须互相引用。

（不放宽 `OptionPremiumCommInfo` 本身、保持 `:1763` 的 "never turn the received premium into permission to open a short" 安全不变式——这个判断是对的，应当保留。）

### P0-2 持仓读路径本身会重建键，"清理零持仓键"不足以达成 §9.2 门槛

§6.2/§6.4.3/§9.2 反复要求："归档后同步清理 `positions` / `long_positions` / `short_positions` / `d_credit` 零持仓键与专属 `comminfo`，使每步估值严格 `O(当前持仓合约数 + 未完成订单数)`，逐事件全目录扫描与历史零持仓全扫描计数为零"。方向正确，但计划未记录三个既有代码事实，使该门槛**按现文不可达**：

1. **键就是 `Data` 对象**：`bbroker.py:644-645 _position_storage_key(data) → data`，故"清理键"等价于"框架对该 Feed 的又一条强引用"，与 §6.3 第二层"框架强引用归零"必须写成同一条验收（现文分列两处，未互相引用）。
2. **`defaultdict` 读即写**：`positions/long_positions/short_positions/d_credit` 均为 `defaultdict`（`:376-377`、`:400-401`、`:439-444`），而估值/查询路径使用**下标读**而非 `.get()`：`_get_value_dual_side` 的 `:1012-1013`、`_iter_dual_side_positions` 的 `:679-681`、`_get_value_net` 的 `:1089`。任何一次对已删键的读取都会立刻把空 `Position` 重新插入，删除动作被自身撤销。
3. **每次估值重建并集**：`:1009-1010` 与 `:701` 每步执行 `set(self.long_positions) | set(self.short_positions) | set(self.positions)`——这是 `O(三字典历史键总数)` 的集合分配，光删键改不了复杂度上界，且与"逐事件全目录扫描计数为零"的计数量纲冲突（该计数当前会统计到并集构建）。

还有一个计划未预见的**交互故障**：一旦任何路径重新插入已归档 `Data` 的键，`_get_value_dual_side:1020 data.close[0]` 就会命中 §6.3 第一层的 `_ArchivedLinesSentinel` 并抛 `ArchivedDataAccessError`——即在账户估值内部抛出，运行以难定位的方式中止。用户完全合法的 `strategy.getposition(archived_data)` 即可触发。

要求：

1. §6.2/§6.3 增加"**读路径准入**"合同：估值、`getposition`、`_iter_dual_side_positions` 不得对已归档键使用 `defaultdict.__getitem__`；改为显式活跃集合迭代或 `.get()`。
2. §9.2 把"零持仓全扫描计数为零"改述为可断言的量：**每步估值迭代项数 == 当前活跃非零持仓数**，并新增"归档后连续调用 100 次 `getposition`/`get_value` 不新增任何持仓字典键"。
3. AC52-15 增加反例：`getposition(archived)` / `get_value()` 在归档后必须返回**定义良好的结果**（明确空仓值或专用错误），绝不允许从估值路径抛出哨兵异常。
4. 推荐同规则合约共享 `CommInfo` 一句（§6.2 已写）应升级为**硬性要求**，否则十万个专属 `comminfo` 条目使"清理 `comminfo` 键"成为逐合约 O(1) 删除但仍是十万次字典操作。

### P0-3 归档模式与既有历史入口 / 静态默认 `runonce·preload` 的边界未定义

实测 `_cerebro/execution.py:359-360` 存在一条**现役**历史通道：

```
for orders, onotify in self._ohistory:
    self._broker.add_order_history(orders, onotify)
```

以及 `self._fhistory` → `set_fund_history(...)`（`:356-357`）。§6.4 通篇未提及它们。而 §3.1 明确要求"固定 Feed 的普通历史逐 bar 回测也可**单独**启用 `configure_history_policy()`"。由此产生 R0 必须冻结、现文却空白的三问：

1. 归档模式与 `_ohistory`/`add_order_history` 是**互斥**、**共存**还是**替代**？两者同时启用时 `Broker.orders` 的语义（既有回放单是否计入 ≤4,096 配额、是否进入 SQLite）未定。
2. 本仓库 `Cerebro` 默认 `preload=True`、`runonce=True`（`cerebro.py:425-428`）。**静态**回测调用 `configure_history_policy()` 而保留默认值时，是启动前拒绝，还是强制降级到逐 bar？§3.2 只对**动态模式**声明了 `runonce/preload` 不支持；AC52-01 的"不支持组合在打开行情源前拒绝"主语也是动态模式。§8.1 又要求"归档开/关配对"在**静态**模式逐通知比对——runonce 路径下根本无法逐 bar 落盘。这是合同缺口，不是措辞问题。
3. 归档只读回读要求"不依赖存活的 Cerebro/Strategy/Feed"，但 `runonce` 路径的指标推进与 `notify_*` 投递时机不同；若答案是"拒绝"，需在互斥矩阵新增一行 `history_policy × {runonce, preload, oldsync, _ohistory, _fhistory, 多 Strategy}`。

要求：在 §7 R0 退出条件里显式列出"互斥矩阵须覆盖上表 6 个维度 × {动态模式, 仅归档静态模式} 两列"，并把 §3.2 的不支持清单拆成**动态模式**与**归档模式**两张表——现文混排在同一段，实现者无法判断哪些约束只属于动态模式。

## 4. P1 — R0 冻结前应一并处理

**P1-1 §2 源码行号锚点系统性失效（3 处，见 §2 表 #5/#6/#7）。** 三处锚点在其**声明的两个基线**（`dd33dd1d1`、`8cc8f14c7`）上都不成立：`strategy.py:1357-1381` 实为 `_getminperstatus` 函数体而非 `_fast_simple_next`；`bbroker.py:697-705 / 839-847` 实为 `_iter_dual_side_positions` 与 `set_slippage_fixed`。危害不止排版：R2/R3 的改动就落在这几段热路径，按错锚点定位会改到语义完全不同的函数。建议 §2 表格的"源码入口"列以**「文件 + 符号名」为主锚**，行号仅作辅助且必须标注复核 commit。

**P1-2 复核基线落后 HEAD 一个同日提交。** 计划把 `8cc8f14c7` 记为 v1.2 基线，但 HEAD `301da2d53`（2026-12-09 00:12，与 v1.2 同日）已改变 §3.2 引用的 `TradeLogger` 现状（新增 opt-in 轮转与 `record_limit`）。计划已自带缓释条款（"实施 R0 前应重新记录实际 HEAD 和已有工作区修改"），但 §3.2 的正文措辞应按 HEAD 收紧为：能力检查的任务是**校验 `report_max_records` / `max_file_bytes` 是否显式配置为有界值**，而非把 `TradeLogger` 当作"无界 Observer"整体拒绝——否则会把已有可复用机制误列为新增风险面，并给实现者一个错误的拒绝默认值。

**P1-3 "已合入迭代 53–79 的核心引擎演进"表述会误导。** 提交历史确实含迭代 53 相关提交（`git log HEAD --grep="iteration 53"` = 14 条），包括 `d35c754d4 chore: snapshot iteration 53 refactoring work in progress` 与 `31b9cc20c Stop iteration 53 after refactor for user review`；而仓库 AGENTS.md 记载**迭代 53 已由用户于 2026-11-02 确认废弃（未成功）**，其"重构后停止等待审阅"的约束不再适用、文档仅作历史参考。因此"已合入迭代 53–79"会被读成"迭代 53 已被验收合入"。建议改为按 SHA 区间表述（`dd33dd1d1..8cc8f14c7`，另注 HEAD = `301da2d53`），并单列一句"该区间含迭代 53 的 WIP 快照提交，其成果未验收，本计划不得据其主张任何已通过能力"。

**P1-4 缺少静态模式性能回归门槛。** §9.2 的动态侧阈值很严（B1 比值 ≤1.20 / p95 ≤1.25、逐项操作计数），但**没有一条 AC 约束"既有静态路径不被拖慢"**。R2 要在 `_runnext`、`Strategy._next`、`Broker._get_value`、`OrderData.clone/addbit` 里加分支，而这些位置所在的 Line 热路径在本仓库被明确当作敏感区（`lineiterator.py:585`、`:651`、`:692` 的 `# PERFORMANCE: try-except instead of hasattr`，`:1580`、`:1595` 的 `_stage2` 分配优化，`linebuffer.py:844` 的 `bindings` 空判短路），且已有 `make test-performance` 墙钟门禁（`Makefile:38-39`）。AC52-20 只验结果不验耗时。建议 R0 增补：静态基准模式在既有 performance 关键项上逐项比值 ≤1.05（或采用仓库现行 performance 门禁阈值），否则动态模式会以静态侧的常数开销为代价换取 B1 PASS——这正是 §1 第 6 条"不能只用策略少循环了作为引擎优化验收"想防的反面。

**P1-5 iter28 门禁有三个维度计划未记录（虽已避开主干）。** 计划正确抓住了"19 描述符 + 星号导出"，实测该同一测试文件还锁定：(a) `actual_descriptors == baseline["descriptors"]`，即**任一既有描述符的 `repr(default)` / `type_.__name__` / `doc` 改动都会 FAIL**（`:101-111`）；(b) `cerebro_api` 内 **103** 个既有公开成员的 `kind` 与 `signature`（`:84-99`）；(c) `test_fresh_import_exports_and_type_identity_match_presplit_baseline` 以 `default` 与 **`light`** 两种模式各跑一次子进程，比较 40 名 `cerebro_star` 与 `identity`（`:118-131`）——即新增代码必须同时兼容 `BACKTRADER_LIGHT_IMPORT=1` 分支（`backtrader/__init__.py:52-59` 显式枚举导入）。注：`root_namespace`（324 项）由 `scripts/iter28_m0_exports.py` 导出但**未被断言**，因此新增顶层 `bt.<name>` 符号目前不受门禁——不要把这一点写进计划当作约束，但**不要**据此在 `cerebro.py` 里放公开模块级名字，`cerebro_star` 会立即失败。建议 §4.2 的兼容条款补这三句。

**P1-6 R5 无墙钟 / 磁盘 / 算力预算。** 按 §9.1–§9.3，R5 至少包含：B1 三档 × 三轮配对且交换顺序（§9.2）、B2 十万合约十年、B3 3.84M bar、B4 三档 × `tradehistory` 开/关 = 6 次完整运行（含 1,000,000 单档）、B5 两档各 200,000 片段、B6 50,000 关联组，且 §9.2 明令"单进程 `base` 串行、不得同时跑 xdist/coverage/其他性能任务"。计划只说"实施 R0 固定机器"，没有预计墙钟、磁盘产出（百万单 SQLite 产物 + 2.5M/3.84M bar 合成行情）、失败后单档重跑策略，也没有"降级但仍可判定"的中间档。这是**排期风险而非设计缺陷**，但 R5 落在最后，一旦超预算就会以"放宽阈值"压力收场——而 §9.2 已自我禁止放宽。建议 R0 交付一页预算表（含最长单档时长与总时长上限），超限时的处理写为 `BLOCKED` 而非改门槛。

**P1-7 §10 回归清单未覆盖 `tests/unit/execution/`，且那里已有 2 个基线失败。** 实测（`pytest --collect-only`）：

```
tests/unit/execution/test_strategy_notification_journal.py:17
tests/unit/execution/test_iter77_notification_journal_recovery.py:16
E   ModuleNotFoundError: No module named 'backtrader.brokers.btapibroker.strategy_notification_journal'
```

该模块既不在工作区也不在 `git ls-files`（`backtrader/brokers/btapibroker/` 实际只有 `__init__.py`、`btapi_broker.py`、`order_translator.py`、`service_recovery_attestation.py`）。这是**先于本计划的仓库基线缺陷**，不是计划的错，但对计划有两点直接影响：(1) §10 的命令清单不含 `tests/unit/execution/`，R4"全策略与静态回归"会在带病基线上判 PASS；(2) 这两个测试描述的正是一个**既有的 SQLite 通知日志层**（`backtrader/errors.py:351/:404` 亦引用 `state/execution_routing.sqlite`）。§6.4.2 要求"不同时建设多套历史后端"，却没说明本计划的 SQLite sink 与该 journal 的关系——这是本计划唯一一条**可能在事后被认定为重复建设**的设计。建议 R0 增加"既有 SQLite 持久层清单与归属边界"一节，并把两个失败测试作为已知基线缺陷登记在 §2 诊断里。

**P1-8 DRAINING 收尾与既有优雅停机契约未声明复用。** 引擎已存在一套同构机制：`_cerebro/lifecycle.py:86 _record_live_bar_cohort_winddown(status, reason)` 的合法状态迁移、`runnext.py:25 _LIVE_COHORT_WINDDOWN_TICK_BUDGET = 64` 的有界收尾 tick、`runnext.py:512-521` 通过 `request_shutdown` / `notify_idle` / `shutdown_requested` / `shutdown_ready` 探测的策略侧停机契约（`notify_idle` 空钩子在 `strategy.py:3639`），以及 `futures/rollover.py:241`/`:243` 的 `COHORT_STATE_NOT_RESET` / `COHORT_REWARM_INCOMPLETE` 式失败分类。§5.1 的 DRAINING 与 §5.2 第 3 条的挂单收尾与之语义高度重叠。计划应显式声明"复用同一停机契约与状态迁移表"或"刻意不复用并说明理由"，否则会出现两套并行的收尾状态机——`live_bar_cohort` 已在 §3.2 被列为互斥项，两套收尾语义并存时互斥检查反而更难写。

## 5. P2 — 建议（不影响 R0 冻结）

**P2-1 §6.1 窗口保护第 3 条与既有实现重复。** `linebuffer.py:586-600 minbuffer` 已经是单调不减（`if self.mode != self.QBuffer or self.maxlen >= size: return`）。建议改写为"复用既有 `minbuffer` 单调语义，禁止新增任何缩小/重置/清空共享标的窗口的入口"，避免实现者再造第二套窗口管理并引入两条不一致的窗口规则。

**P2-2 §2 行4 的短路条件应完整列出。** 见 §2 表 #6：`_fast_simple_next` 还要求无 Analyzer、无 Observer、无 LineActions、`_skip_empty_notify`。据此可推出一个计划未说的结论：§6.3 推荐的动态配置（账户级 Analyzer + 事件收集器）本身就使 `_fast_simple_next` 为 False；真正危险的仅是"1 固定 Feed + 裸策略 + 无分析器"这一最小配置。计划的禁用要求**应当保留**（它是正确且必要的设计约束，把隐式条件变成显式门禁），但风险描述宜按此收窄，避免 R2 把它实现成"动态模式无条件改写 `Strategy._next` 绑定"这种侵入性更强的改动。

**P2-3 B1 阈值相对"零全目录扫描"偏松。** 若操作计数断言（目录查询次数、活动集合遍历次数、Broker 估值项数均为 O(活跃)）已经落实，1,000 → 100,000 的稳态单步比值应接近 1；≤1.20 / p95 ≤1.25 会容忍一层未声明的 `O(log N)` 或缓存局部性效应。建议 R0 说明该裕量的来源（分配器/页缓存噪声？），或改为"操作计数为零 ⇒ 比值 ≤1.05；仅在操作计数证明成立后方可使用 1.20 裕量"。

**P2-4 归档产物的体积与生命周期未定义。** §9.1 要求报告生成磁盘量，但无 DB 体积预期（百万单 + `tradehistory=True` 约 500 万–800 万行）、无 `run_id` 唯一性与同 profile 重跑冲突规则、无产物保留/清理策略。建议 §6.4.2 补一小节。

**P2-5 两处措辞可下调 / 收紧。** (a) §10 的打包提醒在 `find_packages` + `include = ["backtrader", "backtrader.*"]` 下只需新增 `__init__.py` 即自动纳入，风险低于暗示（保留该检查仍正确，`pyproject.toml:48-49` 的 `package-data` 才是要手工看的地方）。(b) §4.2 的 `notify_data_state(event)` 缺事件类型枚举与幂等语义——§5.1 只写了"重复退出请求不得重复关闭/记账"，未写回调侧是否幂等去重。建议在 R0 定死事件种类闭集（上市 / 预热完成 / 晋升 ACTIVE / 进入 DRAINING / 截止 / 结算 / 归档 / 失败）及每类的重复投递规则，并注意 §5.3 阶段 4 的投递目标列表与 §4.2 的回调名需一致。

## 6. 这份计划做对了的部分

值得明确保留、不要在后续修订中被磨掉：

- **"从受管活动集合及实际调度集合退出"的定义**，以及"不让策略直接 `self.datas.remove()`、不把旧 Feed 改名复用"。加上"动态 Feed 不进 `Cerebro.datas/feeds/datasbyname`、`getdatabyname` 只查固定 Data"——这一刀切得干净，避开了改动全框架别名体系这个最大爆炸半径。
- **不新增 `Cerebro` 类级 `ParameterDescriptor`、改用显式配置方法 + `_` 前缀私有导入**，实测确实同时避开"恰好 19 个描述符（含 default/type/doc 值等）"和"40 名 `cerebro_star` 在两处导入模式下相等"两道门禁。§2 行1 与 §4.2 是本计划工程判断力的最佳样本。
- **动态指标不进 `Strategy._lineiterators[IndType]`**。这不是保守，而是正确：`strategy.py:1434` 每步遍历该列表推进指标，`lineiterator.py:1569 updateminperiod` 又用它的 `max(_minperiod)` 抬高宿主最小周期——一旦注入，十万合约会让全局 `next` 停等。计划"不能使所有品种重新等待"一句抓到了真实机制。
- **双层释放协议 + `ArchivedDataAccessError`**（访问即抛，绝不返回旧价或 0.0）比"观察 RSS 下降"强得多，并正确指出"仅观察 RSS 下降或调用 GC 不算释放证明"。
- **`_BoundedExBitRing` 的 `base_offset` + 越界即抛内部不变式异常**，精确对应 `order.py:403/:394` 的 `len(exbits)` 相对索引语义——这是全文最见功力的一处诊断。
- **分片文件 + 字节偏移布局**（规避 macOS 十万碎文件 inode 抖动）与"未激活合约 `factory/open/read == 0`、分片句柄数计入受管预算"，使惰性读取可被计数证明而非计时推断。
- **合成数据与真实数据的显式分层**（"这是合成日历，不冒充交易所十年真实数据"）、`PASS/FAIL/NOT_RUN/BLOCKED` + 局部通过仍记 `INCOMPLETE`、"严禁先释放内存原记录再报告写入失败"、"不得跑完后放宽阈值"——这些反向条款是这份文档最有价值的部分。
- §8.1 拒绝"只用最终收益 / NaN 交集"验收、要求未成交/撤销/到期/拒绝通知逐条比对、要求 golden 由**独立**账本而非新实现自生成。
- AC 编号冲突处理（三个"迭代 52"主题目录，实测两个同级路径确实存在）与统一 `dynamic_data` / `order_history_archive` 证据标识。

## 7. 建议的 R0 退出条件增补（可直接并入 §7）

1. §6.2 期权模型改为"权利金现金流与角色化费用的生效函数已指名，并有只走单路径的负例"（P0-1）。
2. §6.2/§6.3/§9.2 合并为一条"**持仓读路径准入**"合同：禁止 `defaultdict.__getitem__` 触达已归档键；估值项数 == 活跃非零持仓数；100 次读不产生新键（P0-2）。
3. §3.2 拆为「动态模式互斥表」与「归档模式互斥表」，两表均含 `_ohistory`/`add_order_history`/`_fhistory`/`runonce`/`preload`/多 Strategy 六行（P0-3）。
4. §2 "源码入口"列改为文件 + 符号名为准，行号标复核 SHA（P1-1）。
5. 记录 HEAD = `301da2d53` 并按其收紧 `TradeLogger` 措辞（P1-2）；把"迭代 53–79"改为 SHA 区间并声明迭代 53 未验收（P1-3）。
6. 新增 1 条静态侧性能 AC（比值门槛，P1-4）。
7. 在 AC52-01 写全 iter28 门禁三维（描述符值等、103 公开成员签名、`default`/`light` 双模导出，P1-5）。
8. R0 交付算力/磁盘/墙钟预算页，超限记 `BLOCKED`（P1-6）。
9. §10 回归清单加入 `tests/unit/execution/`，并把 2 个既有 collect 失败与既有 SQLite journal 归属登记进 §2（P1-7）。
10. DRAINING 收尾与 `request_shutdown`/`notify_idle`/`winddown` 契约的复用声明（P1-8）。

## 8. 本评审未覆盖 / 仍存疑

- 未执行 B0–B6（功能不存在，无实现可测）；未实测 `make test-strategies`（约 9 分钟量级）与 `make test-performance`，仅核对了命令定义与解释器口径。
- `InstrumentCatalog ≤128 MiB`、B2/B4–B6 `≤2 GiB` 为静态推算，判断"可达成但紧张"：100,000 合约 × 约 20 字段 ⇒ 约 1.3 KB/合约，叠加 40–50 万条静态事件索引的 Python 对象开销后仍可能顶到预算；计划已提供 SQLite 只读目录后端作为退路（§4.1），该退路选择正确，但未给出"预算超支即切换"的判定点。建议 R1 加一步纯目录构造的原型测量，早于引擎接线。
- 跨仓侧（`bt_api_py` / `bt_api_risk` / `bt_api_execution`）仅核对了 `backtrader/account_book.py` 的入口形态，未核对 SDK 侧对应实现；P0-3 的互斥矩阵若涉及 SDK 侧账户簿，须在实施前另行核对。
- 其他迭代目录（含迭代 28 门禁的验收记录、迭代 60 的 `_ohistory` 相关文档）按用户"只允许查看本迭代计划与相应代码"的约束**未阅读**；P0-3/P1-7 中关于既有机制意图的判断仅基于源码实测，若既有文档另有明确设计意图，应以其为准修订本条结论。
- 本文件按仓库 AGENTS.md 约定以 UTF-8 BOM 保存；同级 `迭代计划.md` 无 BOM（本目录既有例外），未作改动。

---

评审日期：2026-12-09 ｜ 评审基线：`dev` @ `301da2d53` ｜ 被评审文档：`迭代计划.md` v1.2
