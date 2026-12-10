# 迭代52（动态 Data 生命周期管理）计划评审 — glm5.4

评审对象：本目录 `迭代计划.md`（工作区当前版本，v1.2，2026-12-09，含未提交修改）。
评审范围：仅该计划与计划所引用的仓库源码；未参考其他评审文档。
源码基线：`dev` @ `301da2d53`（2026-12-09）。该提交晚于计划声明的 v1.2 复核基线 `8cc8f14c7` 一个提交，增量 `301da2d53` 只改动 `observers/trade_logger.py`、五个 gateway runner 及其测试，不触及计划引用的引擎/Broker 路径。
评审性质：静态计划评审 + 源码对照，未运行任何功能或性能测试。

## 总体结论

**计划质量高，可作为实施基线；建议在 R0 冻结前修订以下问题后再进入 R1。**

计划对核心引擎（`Cerebro` 门禁、`_runnext` 短路、指标 owner 解析、`LineBuffer.bindings`、Broker 持仓扫描、Order/Trade 引用链）的源码判断经逐项核对**全部成立**，规模基准 B2–B6 的内部数字自洽。主要不足集中在三类：

1. 第 2 节基线表的**行号引用普遍与当前源码不符**，部分行号指向完全无关的函数；
2. 若干关键机制只写了"要求"，没有写到**可执行的改动锚点**（在哪一层拦截、现有哪个短路条件需要扩展），R2/R3 实施时容易遗漏；
3. 若干**验收口径需要写明计算方式**（并发存续数、B1 比值门槛的用途），否则实测时容易出现"数字达标但含义不同"的争议。

## 一、源码断言核对结果

| 计划断言 | 核对结果 | 依据 |
|---|---|---|
| `Cerebro` 类级 `ParameterDescriptor` 恰好 19 个，签名/`cerebro_star` 导出被冻结 | ✅ 成立 | AST 统计 19 个；`test_cerebro_iter28_compatibility.py:101-115` 断言数量、签名、MRO 末尾 `(ParameterizedBase, object)`；`cerebro_star` 在子进程中比对 |
| 4.2 采用显式配置方法而非新增描述符可兼容门禁 | ✅ 成立 | 同上；`add_live_bar_cohort` 即为同类先例（`cerebro.py:553`） |
| 单固定标的 + 动态宇宙会误入 `data0_direct_load` 短路 | ✅ 成立且**确有必要** | `single_data = len(datas) == 1`（`runnext.py:623`）；`_fast_simple_next` 要求 `len(self.datas) == 1`（`strategy.py:2018-2027`）。动态 Feed 不进 `self.datas`，因此标准用法恰好满足短路条件 |
| `_prepare_run` 运行前遍历所有 Data 做 reset/start/preload | ✅ 成立 | `execution.py:365-390` |
| CSV `fromdate/todate` 在读取记录之后过滤；`start` 打开文件 | ✅ 成立 | `feed.py:1357` 打开；`feed.py:1016/1021` 在 `load()` 内过滤 |
| 跨源 `addbinding` 在被依赖 Line 上留下正向强引用，每次 `set()` 遍历 | ✅ 成立 | `linebuffer.py:1114-1124`（`bindings.append`）；`linebuffer.py:845-861`（每次 `set` 遍历）；调用点 `lineseries.py:605/1184/1525/1547/1587/1612`、`indicator.py:547` |
| `DynamicIndicatorScope` 在 `OwnerContext.set_owner(scope)` 下构建可避免注册进 `Strategy._lineiterators` | ✅ 成立 | owner 解析优先取 `OwnerContext.get_current_owner(LineIterator)`（`lineiterator.py:901-910`），再回退 `OwnerContext(Strategy)`（`:940-943`）及 `datas[0]._owner`（`:1482-1504`） |
| 动态指标对固定标的调用 `minbuffer` 会改共享窗口；`Strategy.qbuffer` 会 `reset()` 固定标的 | ✅ 成立 | `LineIterator.qbuffer` 对 `self.datas` 调 `minbuffer(self._minperiod)`（`lineiterator.py:2203-2204`）；`Strategy.qbuffer` 对 `self.datas` 调 `data.qbuffer()`（`strategy.py:678-679`，内部 `reset()`，`linebuffer.py:574`） |
| `_execute` 对带 `getpremiumvalue` 的 CommInfo 拒绝空头开仓 | ✅ 成立 | `bbroker.py:1763-1771`、`1988` |
| Broker 持仓按 Data 为键，估值遍历持仓字典 | ✅ 成立 | `_get_value_net` 的 `for data in datas or positions`（`bbroker.py:1085`）；`next()` 利息循环 `for data, pos in self.positions.items()`（`:2569-2577`）；逐日结算 `:2633-2640` |
| `BackBroker._no_open_positions` 可短路全零仓场景 | ⚠️ 计划未提及 | `bbroker.py:2544-2548, 2657`。这是**已有的**全部无仓短路；一旦任一合约有仓，上述三个循环仍会遍历包括零仓键在内的整个 `positions` 字典，计划对 O(N) 的判断不受影响 |
| `OrderData.exbits` 为 deque，`p1/p2` 为 `len(exbits)` 相对索引 | ✅ 成立 | `order.py:259-260, 394, 403` |
| `Order.clone()` 共享 `p`，`executed.clone()` 浅拷贝共享 `exbits` | ✅ 成立 | `order.py:735-736, 412-413` |
| `Strategy._fee_correction_trades` 按 `order.ref` 留存 Trade 强引用 | ✅ 成立 | `strategy.py:3195/3222`（写入）、`:3247-3253`（映射） |
| `TradeHistory.event.order` 持有 Order 强引用 | ✅ 成立 | `trade.py:108` |
| `Trade.ref` 为单调序列，可复用为 `trade_instance_id` | ✅ 成立 | `trade.py:246` |
| `Order.Close` 在退市后无下一根 bar 时不会触发 | ✅ 成立 | `_try_exec_close` 要求 `dt0 > created.dt` 且 `dt0 >= dteos`，否则只记 `pannotated`（`bbroker.py:2151-2173`） |
| `TradeLogger` 为"未设置旋转/有界上限的全量文件型"Observer | ⚠️ **与当前 HEAD 不完全一致** | 当前 `TradeLogger` 已有 `report_max_records`（默认 100）有界 deque（`trade_logger.py:415-424`）和 opt-in `max_file_bytes` 轮转（`:1582-1594`，`301da2d53` 新增）。真正的问题是它**只遍历 `owner.datas` / `placeholder_data` / `_hft_data_refs`**（`:2305-2326`），不读 `broker.positions` 也不感知动态集合——动态模式下会**静默漏记所有动态合约持仓**，这才是计划 3.2 要防的情形，但计划未点名处置 |
| `PositionsValue` / `Leverage` 按固定 `datas` 列输出 | ✅ 成立 | `analyzers/positions.py:96-118`；`analyzers/leverage.py:137` |
| `TradeAnalyzer` / `TimeReturn` / `DrawDown` 基于通知和账户价值，与动态成员无关 | ✅ 成立 | `tradeanalyzer.py:113`、`timereturn.py`、`drawdown.py` |
| `CsvSink` 仍全量收集 | ✅ 成立 | `research/sink.py:242` 继承 `MemorySink` |
| B2/B3/B4/B5 规模数字自洽 | ✅ 成立 | 程序核算：2,608 个工作日 session；100,000 合约 × 25 bar = 2,500,000；3,200 × 1,200 = 3,840,000；B5 需 ≥200,004 根；B4 通知 3Q、闭合 Trade Q/2 |
| 新增子包需纳入打包清单 | ℹ️ 说明性 | `setup.py`/`pyproject.toml` 均用 `find_packages(include=["backtrader","backtrader.*"])`，新增带 `__init__.py` 的子包会自动纳入；作为验收项保留即可，不需要改打包配置 |

## 二、必须修订（阻塞 R0 冻结）

### M1. 第 2 节基线表行号大面积失效

计划多处行号指向当前源码中无关的函数：

| 计划写法 | 实际位置 |
|---|---|
| `_cerebro/runnext.py`（424–526行）极速短路 | 短路条件 `runnext.py:659-701`；循环体 `:721` 起 |
| `strategy.py`（1357–1381行）`_fast_simple_next` | `_getminperstatus` 在 `:1356-1379`；`_start` 在 `:1935`，`_fast_simple_next` 赋值在 `:2018-2038` |
| `brokers/bbroker.py`（697–705、839–847行）期权空头拦截 | 实际在 `:1763-1771` 与 `:1988`；697 行附近是 `_iter_dual_side_positions`，839 行附近是 `set_slippage_*` |
| `_cerebro/runnext.py`（424–526行）与 `Strategy._start`（`_fast_simple_next`） | 同上 |

计划第 39 行声明 v1.2 复核基线为 `8cc8f14c7`，而该提交到当前 HEAD 之间没有改动这些文件，说明这些行号在 `8cc8f14c7` 时就已经不准确，不是基线漂移所致。建议：R0 冻结时统一改为「文件 + 符号名」引用（如 `BackBroker._execute` 中 `opened < 0 and callable(getattr(comminfo, "getpremiumvalue", None))`），行号仅作辅助并注明基线提交。

### M2. `TradeLogger` 合同需按当前代码重写

第 55 行与 3.2 节对 `TradeLogger` 的描述基于旧状态。当前代码：
- 记录缓冲已经有界（`report_max_records` 默认 100）；
- 文件轮转是 opt-in（`max_file_bytes`，默认 0 不轮转）；
- **`_iter_position_datas` 只看 `owner.datas` 等固定引用，不看动态集合**。

因此动态模式下的真实风险不是"无限留存"，而是"持仓快照静默漏掉所有动态合约"。计划应明确 `TradeLogger` 的处置：要么列入启动前拒绝清单，要么要求其通过 `Strategy.active_datas`（或显式注入的持仓视图）枚举动态合约，并把 `log_positions=True` + 动态模式 + 未适配列为能力错误。AC52-02/AC52-17 应增加对应反例。

### M3. 撮合"新鲜度门控"缺少改动锚点

计划 5.3 第 3 点和 6.2 要求"无本步有效真实行情的动态合约不得按陈旧报价撮合"。源码中撮合的唯一时间条件是 `dt0 = order.data.datetime[0]; dt0 > order.created.dt`（`bbroker.py:2129, 2151-2154`）。对"本步无新 bar"的合约，`datetime[0]` 不变，若订单在更早 bar 提交，该条件**仍然为真**，会按旧 bar 成交。计划应指明：在 `BackBroker.next()` 的 `try_exec` 之前（或 `Strategy.buy/sell` 进入 `pending` 时）加入"该 Data 本步有新 bar"的检查，且该检查只在动态/归档模式下生效，不改变静态语义。否则 R3 很可能只实现"拒绝 DRAINING/ARCHIVED 下单"而漏掉 ACTIVE 但本步无行情的情形。

### M4. `_BoundedExBitRing` 必须声明"原单与通知副本共享同一 deque"的前提

`Order.clone()` 后 `obj.executed = self.executed.clone()`，而 `OrderData.clone()` 是 `copy(self)`，`exbits` 仍为**同一个 deque 对象**（`order.py:412-413`）。计划 6.4.3 的滑窗协议以"存在尚未消费的通知副本其 `p1 < base_offset` 则抛异常"为保护，这是对的，但需要补两条明示：
1. `popleft()` 作用于共享 deque，任何仍持有该 deque 的 clone 都会看到缩短后的窗口——因此水位判断必须遍历**所有**仍存活的 clone 的 `p1`，而不只是原单的；
2. `OrderData.__len__`（`order.py:299-300`）和 `__getitem__`（`:303-304`）直接暴露 `exbits`，滑窗后 `len(order.executed)` 将不再等于累计成交次数；计划 6.4.3 已说"非标自定义代码明确报不支持"，但应点名 `__len__/__getitem__` 这两个公开入口在归档模式下的行为（报错 / 返回 `total_count` / 返回窗口长度），并加入 AC52-28。

### M5. B2 峰值并发口径与尾部空活动集合预期未写明

B2 设计为"前 2,500 个 session 每天上市 40 个合约，每个 25 根 bar"，稳态并发 `25 × 40 = 1,000`。但 B2 同时要求"声明窗口预算 64 格"且 `SMA5/EMA5`。25 根 bar 的合约在 QBuffer 下最多只需 25 格，64 格预算不会被打满；这与"峰值并发存续 1,000（含预热）"不冲突，但计划应明确：
- 并发 1,000 的计算口径是"已上市且未走完 25 根 bar"的合约数（含 WARMING），预热完成后允许交易的数量会小于 1,000；
- 5.2 第 4 点"至少一个覆盖回测区间的固定时钟来源"在 B2 中由固定标的承担，第 2,525 个 session 后无合约上市，剩余 84 个 session 用于验证空活动集合下时钟推进，这部分应在 AC52-08 的 B2 子项中明确写出预期（预期为：无动态事件、无交易、时钟正常走完）。

## 三、建议修订（不阻塞，但影响实施质量）

### S1. `orderstatus` 的 O(N) 扫描应纳入热点清单

`BackBroker.orderstatus` 通过 `self.orders.index(order)` 查找（`bbroker.py:1291-1305`），在 `orders` 不再无限留存后应改为活动表查询；计划 6.4.3 第 1 点已提到"为 `orderstatus` 提供兼容返回"，建议在 AC52-07 的热点访问集合中显式加入 `orderstatus`。

### S2. 第 2 节 `_fee_correction_trades` 的"回测增长来源"描述需收窄

`_apply_fee_corrections` 只在 `order.info["fee_corrections"]` 非空时动作（`strategy.py:3269-3273`），该字段由 provider 侧 `ServiceRecoveryBrokerMixin` 写入，纯回测 `BackBroker` 不产生。第 53 行/第 62 行诊断中"登记 200 条 `order.ref -> Trade` 映射"来自 `_addnotification` 对 `exbit.closed/opened` 的处理（`:3195/3222`），与费用修正无关。建议把该条改写为"`_order_last_trade()` 在每笔有开/平量的成交时都会写入 `order.ref -> Trade`，且回测下无任何清理路径"，这样清理合同的理由更准确，也避免实施者误以为只需处理 `fee_corrections` 场景。

### S3. 独立预热与 `Strategy._minperiods` 的关系需再明确一句

计划 6.1 已要求"不触碰 `Strategy._user_minperiod` 或 `_minperiods`"。补充依据：`Strategy._next` 在单数据模式下直接用 `_single_minperiod - _single_minperiod_len_line.lencount` 判断 `prenext/nextstart/next`（`lineiterator.py:2025-2033`），动态合约的任何预热状态都不应进入这条判断；计划可引用该处以说明为何必须用独立作用域的 `_minperiod`。

### S4. 6.3 第一层封存"`lines` 替换为 `_ArchivedLinesSentinel`"需声明对 `LineSeries.__getattr__` 的影响

`Data` 的 `close/open/datetime` 等属性经 `lines` 代理解析；替换 `lines` 为哨兵后，`data.close[0]` 抛 `ArchivedDataAccessError` 是预期，但 `Strategy.getdatabyname`、Observer/Analyzer 中常见的 `getattr(data, "_name", ...)`、`data._name` 以及 `len(data)` 等非行情访问也必须保证不抛错。建议 AC52-15 补一条"封存壳对身份/名称/长度类属性可读，仅行情读取抛错"。

### S5. 5.3 第 6 阶段"清理已确认持久化的终态 Order"与 `Strategy.clear()` 的时序

`Strategy.clear()` 在每根 bar 结束时把 `_orderspending` 整体 `extend` 进 `_orders`（`strategy.py:2244-2251`）。计划 6.4.3 要求归档模式下 `clear()` 不无限累积；建议明确归档模式下 `clear()` 的新语义（例如：仅把本 bar 尚未被 `_notify` 消费的通知保留，其余在归档批次确认后直接丢弃），并注意 `_notify_inner` 在非 quicknotify 模式下读的是 `self._orderspending`（`:3440`），`clear()` 不得在其之前执行。

### S6. 第 9.2 节 B1 门槛的分母应显式写出

"B1 的 100,000 对 10,000 目录场景，稳态单步中位数比值 ≤1.20"：两者活动集合都是 1,000 个合约且无成员变更，差别只在目录规模；如果目录查询已走 ID 映射，理论上比值应接近 1.0，1.20 是一个宽松上界。建议补一句"该门槛用于发现意外的 O(N) 扫描，不代表允许 20% 的线性退化"，与同段的"操作计数必须为零"配套，避免实施时以计时通过替代计数检查。

### S7. 文档路径引用（已核对，无需修订）

第 43–58 行表格中的相对链接经逐个解析核对均有效（`../../../../../backtrader/cerebro.py`、`../../../../../backtrader/_cerebro/runnext.py`、`../../../../../tests/unit/core/test_cerebro_iter28_compatibility.py`、同级 `../迭代52-精简策略与可选运行时/迭代计划.md`、历史参考 `../../../../source/reference/optimization-docs/requirements/迭代52-基于vnpy优化.md`）。此项仅记录核对结果；R0 冻结时如改用符号引用（见 M1），建议同步用脚本复核一次链接。

## 四、确认无问题的部分（供实施直接依赖）

- 4.1 四类集合的职责划分与 `self.datas` 保持固定标的语义，与现有 `Cerebro.adddata`/`datasbyname` 不冲突；
- 5.1 状态机（REGISTERED→WARMING→ACTIVE→DRAINING→ARCHIVED）与 5.3 六阶段顺序，与 `_runnext` 现有"数据通知→broker 通知→策略 `_next`→writer"的顺序兼容，只需在 broker 通知前插入目录/行情/指标阶段、在策略后插入持久化阶段；
- 6.2 `BacktestOptionCommInfo` 不定义 `getpremiumvalue` 即可绕开 `:1763` 拦截，同时不触碰 `OptionPremiumCommInfo`，边界清晰；
- 6.4.2 SQLite 配置（WAL + `synchronous=NORMAL` + `cache_size=-65536`）与"COMMIT 后才释放上游对象"的事务合同一致；
- 7 节 R0–R5 的串行依赖合理；`backtrader/data_lifecycle/`、`backtrader/history_archive/`、`scripts/run_iteration52_dynamic_data_benchmark.py` 当前均不存在，计划也已声明为拟议路径；
- 10 节测试命令与 `Makefile` 的 `BT_CONDA_PYTHON` 约定一致。

## 五、评审项清单

| 编号 | 级别 | 位置 | 问题 | 建议 |
|---|---|---|---|---|
| M1 | 必须修订 | §2 基线表 | 行号引用大面积失效 | 改为符号引用 + 基线提交号 |
| M2 | 必须修订 | §2 L55、§3.2 | `TradeLogger` 描述基于旧状态；真实风险是动态合约持仓漏记 | 重写处置合同，补 AC 反例 |
| M3 | 必须修订 | §5.3-3、§6.2 | 陈旧报价撮合缺少改动锚点 | 指明在 `try_exec` 前加本步新鲜度门控 |
| M4 | 必须修订 | §6.4.3 | 滑窗协议未声明 clone 共享 deque 前提与 `__len__/__getitem__` 行为 | 补充明示并纳入 AC52-28 |
| M5 | 必须修订 | §9.1 B2、§5.2-4 | 并发口径与尾部空活动集合预期未写明 | 补充口径与 AC52-08 子项 |
| S1 | 建议 | §6.4.3-1 | `orderstatus` 为 O(N) 扫描 | 纳入 AC52-07 热点清单 |
| S2 | 建议 | §2 L53/L62 | `_fee_correction_trades` 增长来源描述不准 | 改写为 `_order_last_trade()` 每笔成交写入 |
| S3 | 建议 | §6.1 | 独立 minperiod 的必要性可补源码依据 | 引用 `lineiterator.py:2025-2033` |
| S4 | 建议 | §6.3 | 封存哨兵对非行情属性的影响未声明 | AC52-15 补身份/名称/长度可读 |
| S5 | 建议 | §5.3-6、§6.4.3 | `clear()` 新语义与 `_notify` 时序未明确 | 明确归档模式下 `clear()` 行为 |
| S6 | 建议 | §9.2 B1 | 1.20 比值门槛用途易被误读 | 补充"用于发现 O(N) 扫描"的说明 |
| S7 | 已核对 | §2 表格链接 | 5 个相对链接均有效 | 无需修订；R0 改符号引用时复核 |

## 六、证据与限制

- 本评审只读取了 `迭代计划.md` 与计划引用的源码文件（`cerebro.py`、`_cerebro/execution.py`、`_cerebro/runnext.py`、`strategy.py`、`lineiterator.py`、`linebuffer.py`、`lineseries.py`、`indicator.py`、`brokers/bbroker.py`、`order.py`、`trade.py`、`feed.py`、`observers/trade_logger.py`、`observers/trades.py`、`analyzers/*`、`research/sink.py`、`tradingcal.py`、`futures/calendar.py`、`setup.py`、`pyproject.toml`、`Makefile`、`tests/unit/core/test_cerebro_iter28_compatibility.py`）。
- 未运行任何功能、性能或规模测试；所有"成立"均为静态源码对照结论，不代表行为已验收。
- 规模数字（B2–B5）经程序核算自洽，核算只验证计划内部一致性，不验证可达性。
- 评审基线 `301da2d53` 上的 `TradeLogger` 结论依赖 `301da2d53` 提交（日志轮转/节流）；若回退到 `8cc8f14c7`，M2 中"已有界/可轮转"部分需相应下调为"无轮转"。
