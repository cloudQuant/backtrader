# 迭代52《动态 Data 生命周期管理》计划评审

评审对象：`docs/_internal/opts/requirements/迭代52-动态Data生命周期管理/迭代计划.md`  
评审版本：v1.2（2026-12-09）  
评审日期：2026-12-09  
评审类型：独立计划评审；仅审查目标、架构、源码适配假设、实施轮次与验收可执行性

## 0. 评审范围与证据边界

本次只读取了目标目录的 `迭代计划.md`，以及该计划直接指向或实际涉及的 Backtrader 源码、与计划明确关联的测试入口及构建配置。没有读取其他迭代评审文档、历史验收报告或旧评审结论。

当前实际工作区是 `dev`，`HEAD=301da2d53bc63e314085e20e6e7ad702ec284b98`。该 HEAD 与计划 v1.2 所写复核基线 `8cc8f14c7` 不同，且目标 `迭代计划.md` 本身已有未提交修改。因此，本评审以**当前工作树中的计划文本及当前源码**为依据，不把计划内的历史诊断、基线提交号或 `NOT_RUN` 表格改写成实测证据。

本次完成的仅包括：

- 源码路径与调用顺序核对；
- 生命周期、通知、持仓和历史对象引用关系审查；
- B2/B3 的日期与事件数量计算核对；
- 用当前 `CommInfoBase` 实际调用核对佣金类型语义；
- 评审文档自身的回读与结构检查。

本次**没有**运行动态 Data 功能、订单归档功能、全策略回归、wheel 安装或 B0–B6；这些拟议功能在当前源码中尚未实现。本文件不是 AC52-01–34 的验收记录。

---

## 1. 总体结论

### 1.1 评审结论：有条件通过计划方向，但暂不批准直接进入 R1–R5

建议状态写成：

> **PLAN_CONDITIONAL / R0_REWORK_REQUIRED**  
> 目标和工程约束基本成立，R0 可以继续；在下列 P0 合同补齐并通过反例之前，暂缓 R1–R5 的完整实施和规模投入。

这不是因为功能没有实现——计划已如实声明全部 `NOT_RUN`；而是因为若按当前文本直接实现，若干事序、身份和归档合同会在 R2/R3 才暴露为返工，尤其是：

1. 动态 Data 被排除在 `Cerebro.datas` 之外，却同时要求复用 `exactbars=1` 的有界缓存，现有 QBuffer 扩展链路并不会自然覆盖动态 Feed。
2. 计划将通知入口置于阶段 4、策略决策置于阶段 5，入口顺序可以兼容现有循环；但 Trade 投影完成、用户/Analyzer/Observer 回调消费和归档提交的边界尚未定义。
3. “回调后不可变快照”不足以归档当前共享可变对象；原单、通知副本、Trade 更新和回调视图之间的事务边界尚未定义。
4. 现金结算只改 Broker 的现金/持仓，不会自动闭合 Strategy 的 `Trade` 或产生标准通知；计划尚未给出结算投影协议。
5. 全局 `event_seq`、通知消费水位和运行中快照查询的合并语义仍不完整，直接编码后容易出现同一事件跨层重复、分页跳过或读快照不一致。
6. B4 在价格恒为 100 时无法区分默认百分比佣金和固定每笔佣金；百万单计数虽能验证数量，但不能单独证明经济语义正确。

### 1.2 值得保留的部分

这份计划的优点不是“写得很长”，而是已经把若干容易误判的点落到了真实代码：

- 正确识别了 `_prepare_run` 对全部静态 Data 的 reset/start/preload，以及 `CSVDataBase.start` 的开文件行为。
- 正确识别了 `fromdate/todate` 在 `_load` 后过滤，不能代替惰性激活。
- 正确识别了单固定 Feed 的 `data0_direct_load` 和 `_fast_simple_next` 快路径，需要显式禁用。
- 正确识别了共享 `LineBuffer.bindings` 的正向强引用、QBuffer 的窗口保持，以及动态指标不能污染全局 Strategy minperiod。
- 正确识别了 `Broker.orders`、`Strategy._orders/_trades`、`TradeHistory.event.order` 和费用修正映射的持续留存。
- 正确识别了 `OptionPremiumCommInfo` 的空头安全边界，没有以“支持回测期权”为由放宽现有约束。
- 明确区分了 EOF、无新 bar、停牌、经济到期和结算，禁止用源最后一行自动证明退市。
- 明确要求静态/动态逐事件配对、独立经济账本、完整流式回读、对象引用见证，而不是只比较最终收益或 RSS。
- 明确声明真实十年行情、实盘、发布和崩溃恢复不在本轮完成声明中，证据边界总体克制。

这些基础应保留；以下意见集中在“如何让它可实施且不伪配对”。

---

## 2. 阻塞级问题（P0：R0 必须修改并给出反例）

### P0-01：动态 Feed 不进入 `datas`，但 QBuffer 有界化没有落到这些 Feed 上

**计划位置**：3.1、3.2、4.1、4.2、6.1、9.2；示例固定使用 `exactbars=1`。

**当前源码事实**：

- `_prepare_run` 只对 `self.datas` 做 reset/start/preload（`backtrader/_cerebro/execution.py:338-390`）。
- `runstrategies` 只对 `strat.qbuffer(...)` 调用进行全局有界化（`backtrader/_cerebro/execution.py:544-548`）。
- `LineIterator.qbuffer` 随后递归自己的指标，并对 `self.datas` 调 `minbuffer`（`backtrader/lineiterator.py:2169-2204`）。
- `Strategy` 只接收 `Cerebro.datas` 中固定 Feed；动态 Feed 明确不加入该列表。
- `DataBase.qbuffer` 只有在自身被调用时才对所有根 Line 调 `line.qbuffer`；它还给 `extrasize` 加上了 `_env.datas` 长度条件（`backtrader/feed.py:477-487`）。

**问题**：动态 Feed 由受管注册表创建后，若只调用策略级 `qbuffer(exactbars=1)`，它既不自动在策略 `datas` 中，也没有被显式 `qbuffer`。因此可能仍是完整 Line 数组，直接破坏 AC52-15 和 B2/B3 的缓存上限。与此同时，动态 scope 的 `qbuffer` 若自行调用共享固定源的 `minbuffer`，又可能重置/改变共享缓存，计划已禁止后者但未定义实现顺序。

**必须修改**：

1. 定义唯一的有界化入口：受管 Data 激活时、scope 构造完成时和固定 Feed 的既有 qbuffer 阶段分别由谁调用，不能重复 reset。
2. 固定 Feed 的 extrasize 应基于“固定主从关系/是否需要额外一格”，不能因动态注册表规模而放大。
3. 加入硬性探针：首个动态 bar 前所有动态根 Line、输出 Line 和 LineActions 都是 QBuffer；固定共享源窗口不缩小、不重复推进。
4. 归档哨兵还需覆盖 `LineSeries.__getitem__` 的异常回退、别名缓存 `_line0_cache` 及 `.array` 访问；否则换 `data.lines` 不一定能让旧别名一致失败。

### P0-02：通知入口可以复用，但 Trade 投影与所有消费者的完成边界未定义

**计划位置**：5.3 阶段 3–6、6.4.1、AC52-11/17/32。

**当前源码事实**：

- 主循环先 `broker.next()`，再立即从 `broker.notifs` 逐个调用 `owner._addnotification(...)`（`backtrader/_cerebro/runnext.py:1354-1385`）。
- `_addnotification` 先把通知放进 `_orderspending`，再遍历 `order.executed.iterpending()` 更新/新建 Trade，并生成 `_tradespending`（`backtrader/strategy.py:3082-3245`）。
- 真正 `notify_order/notify_trade` 在策略 `_next()` 内的 `_notify()` 中发送，随后 `_next_analyzers` / `_next_observers`，最后 `clear()` 才移到 `_orders`（`backtrader/strategy.py:1757-1842`、2244-2251、3342-3499）。
- 若 `quicknotify=True`，通知在 `_addnotification` 内立即发送；默认路径则等待下一次策略推进。

**问题**：当前计划把订单/成交/结算/生命周期通知放入阶段 4，把策略调用放入阶段 5；二者在“通知入口”层面与现有结构兼容，因为 `_addnotification` 本来就在 `Strategy.next` 前运行。但计划没有定义通知的投影完成与回调消费边界：

- 在调用策略前，Trade 是否已经由该通知完成更新；
- `notify_order` 里看到的 Trade、`notify_trade` 和 `_tradespending` 是否已存在；
- `quicknotify=True/False` 是否还遵循原有回调时机；
- 只有生命周期事件、没有新 bar 时，是否也调用 `_next()` 从而推进 Analyzer/Observer；
- 阶段 5 新生成的通知会不会在同一轮被错误地清理。

**必须修改**：R0 给出一张逐方法时序表，至少覆盖 `Broker.notify → _addnotification → Trade.update → notify_order → notify_trade → Analyzer/Observer → Strategy.next → clear → archive`。这里的箭头表示需要核对的既有调用链，不是要求把归档挪到另一套回调时点。推荐让归档控制器观测现有投影链，而不是提前把通知发完后再补 Trade。需要分别冻结 `quicknotify=True/False` 的配对预期；不能在归档模式下静默改掉默认回调语义。

### P0-03：当前对象是共享可变的，“终态后存不可变快照”不是充分归档合同

**计划位置**：6.4.1–6.4.3、AC52-27–32。

**当前源码事实**：

- `BackBroker.notify` 保存 `order.clone()`（`backtrader/brokers/bbroker.py:2106-2112`）。
- `Order.clone` 是浅拷贝，仅替换 `executed`；`created`、`p`、`info` 等仍共享（`backtrader/order.py:725-737`）。
- `OrderData.clone` 又只浅拷贝并共享 `exbits`（`backtrader/order.py:397-414`）。
- `OrderBase.__getattr__` 把 `owner/data` 代理到共享 `p`（`backtrader/order.py:542-576`）。
- `TradeHistory.doupdate` 把原始 `order` 写进 `event.order`（`backtrader/trade.py:105-114`）。

**问题**：若在 `_addnotification` 接收通知后、消费前立即生成持久快照，必须固定其字段口径；同一原单的后续状态会继续修改 `status/executed`，且各通知副本的 `p1/p2` 标记不同。只在终态后遍历最终对象无法自动恢复各次原始通知的精确视图，也可能重复保存共享片段。反过来，若清理时清空共享参数，则破坏尚未消费的通知，计划已明确禁止。

**必须修改**：

1. 将**事件值快照**与**供现有回调使用的运行对象**分开。快照在事件被框架接收时按固定字段合同生成，而不是等终态才读可变对象。
2. 定义同一通知对象的生命周期：框架接收序号、投影完成、Strategy 消费、Analyzer 消费、Observer 消费、策略本轮完成、SQLite COMMIT。
3. 原单和通知的 `exbits` 裁剪水位必须取所有存活消费者的最小已消费序号；一个通知已弹出 `Broker.notifs` 不等于已消费。
4. `_order_notification_view` 当前会把 `exbits` 重建成同一容器类型（`backtrader/utils/trade_economics.py:79-112`），拟议 `_BoundedExBitRing` 必须能被这种复制路径正确构造，否则经济不可用分支会失败或变回无界列表。

### P0-04：现金结算的 Broker→Strategy 投影与闭合 Trade 通知缺失

**计划位置**：3.1、5.3、6.2、6.4、AC52-14/17/18/30/32。

**当前源码事实**：

- Broker 成交会更新 Position 和现金、写执行片段并 `notify(order)`。
- Strategy 只有在 `_addnotification` 遍历执行片段时才更新 Trade、识别关闭并生成通知。
- `Trade.update` 通过 `len(data)` 和 `data.datetime[0]` 写入开闭 bar 与时间（`backtrader/trade.py:361-476`）。
- `TradeAnalyzer` 依赖这些通知统计闭合 Trade；它当前并未按 instrument_id 维护动态明细，后续适配需与结算投影共同定义。
- `OptionPremiumCommInfo` 明确不提供卖方保证金事实，Broker 对带 `getpremiumvalue` 的空头开仓拦截（`backtrader/brokers/bbroker.py:1760-1771`、1988-1996）。

**问题**：若结算处理器直接修改现金和持仓，计划要求的“闭合 Trade/结算账目”没有自然产生。若把它伪装成成交，又可能虚构可交易报价、重复手续费、错误触发 OCO/bracket，或在最终 bar 已封存后访问行情。若只发新的 `notify_data_state`，现有 Analyzer 又看不到闭合交易。

**必须修改**：

- 定义专用 `SettlementResult/SettlementEvent`，至少带稳定结算 ID、instrument_id、原 Position/开放 Trade 引用键、结算价来源与时间、经济分解、费用、保证金释放和现金前后值。
- 定义它如何生成一个闭合 Trade 投影，且只通知一次；说明是否允许 `notify_order`、是否新增 `notify_settlement`、Observer/Analyzer 如何订阅。
- 定义结算是否计手续费，避免“开平仓费用 + 结算费用”双计。
- net 和 dual_side 都要覆盖；现金结算处理器不能在仅修改 net `positions` 后遗留 `long_positions/short_positions`。
- 权利金、保证金和 PnL 必须作为不同分项记账。现有 Broker 使用 `comminfo.margin` 写入 `order.executed.margin`（`backtrader/brokers/bbroker.py:1903`、2080），而非动态读取 `get_margin()`；拟议 `BacktestOptionCommInfo` 必须定义实际成交、资金预检和结算释放如何使用同一保证金事实，避免只在注释中声明“已占用”。
- 给出所选模型的逐事件现金与权益分项核对：开仓权利金、开平仓费用、结算损益、现金增减和权益变化分别对账；若模型把卖方保证金实现为可用现金冻结，则“冻结/释放”只改变可用额度，不重复计入现金。必须明确每条腿的开仓现金、可用现金、冻结额、结算现金和最终权益，不能把所有分项混成一个正负号可抵消的公式。
- 缺结算价、重复同内容、重复冲突内容、未注册条款、部分成交未平仓、方向反转均要有反例。

### P0-05：稳定 ID、全局事件顺序和游标快照合同仍不闭合

**计划位置**：6.4.2、AC52-19/30/34。

**问题分解**：

1. `instrument_id` 只写“运行内唯一”，但目录 O(N)、事件索引 ≤128 MiB 和 SQLite 磁盘索引又要求紧凑整型。需要冻结其类型、排序和字典序规则；字符串 ID 按字典序与按整数序不是同一顺序。
2. `event_seq` 被描述为全局单调序号，同时又与 `instrument_id` 组成复合索引。必须说明它是**每运行全局**还是**每合约局部**，由谁分配、何时分配、失败事务是否可重用它，以及“同一阶段按 instrument_id 字典序”与跨阶段全局 `event_seq` 如何共同形成稳定结果。
3. 订单有多个 Submitted/Accepted/Partial/Completed 克隆。仅靠 `(run_id, order_ref, event_seq)` 不足以让外部重试知道“这是同一逻辑事件”，因为重新执行可能分配新 seq。需要持久 `event_id`/通知身份与生产序号分离。
4. `snapshot_seq` 只说明是水位，未规定 LIVE 和 PENDING_FLUSH 如何与之绑定；事件先 LIVE 后落库时，新查询如何看到、旧游标如何固定同一视图、同一条从内存尾部转成 SQLite 后如何去重，尚未定义。
5. 同一个 sink 写入生命周期、订单、成交和结算，若“同刻六阶段”还要保证读事务一致，应明确一次事务覆盖哪些事件，以及失败时哪些内存对象绝不能释放。

**必须修改**：R0 增加一页完整状态表：`event_id`、`event_seq`、`logical_order_key`、`notification_id`、`trade_instance_id`、`snapshot_seq`、`durability`、游标内容。给出“活跃对象→待提交→持久”的两次查询和翻页示例，包含相同事件跨层出现、事务失败重试和分页间新增提交。

### P0-06：固定时钟的覆盖终点、EOF 与纯事件轮仍缺少可执行定义

**计划位置**：4.1、5.2、5.3、AC52-01/08。

**当前源码事实**：

- `Cerebro.run()` 在没有 `datas` 时直接返回（`backtrader/cerebro.py:868-872`）。
- 普通 `_runnext` 每次遍历 `datas`；多 Feed 时 `d0ret = any(...)`，全结束才进入 `_last`/退出；单 Feed 则以主 Feed 的返回为准（`backtrader/_cerebro/runnext.py:1207-1225`、1318-1324）。
- `lastret` 不为零时还能继续调用 broker 和 strategy，但不能用动态 Feed 永远返回 `True` 阻止固定时钟结束。
- `_prepare_run`、writer、timer、最终 stop 都假定 `self.datas` 至少一个且是固定集合。

**问题**：计划 5.2 已要求固定时钟“覆盖回测区间”，但“回测区间”的终点是用户参数、数据 EOF 还是最后一个结算事件尚未形式化，也未说明固定 Feed 提前 EOF 是否属于数据错误。若只把动态 Feed 接入一个旁路列表，纯生命周期事件是否仍调用策略、Analyzer/Observer，以及如何避免重复账户采样，也没有可执行答案。

**必须修改**：

- 明确定义 `fixed_clock_exhausted` 与 `run_exhausted` 不同；后者至少为固定时钟结束、没有未来可触发事件、没有仍需 Broker/归档收尾的对象。
- 有界日历 Feed 必须通过 `Cerebro.adddata` 成为标准固定 Feed，或提供对 `_prepare_run/_runnext/_datanotify` 的完整等价适配；不能仅传一个日历对象就假定有循环。
- 明确无新 bar 的事件轮是否调用 `prenext/nextstart/next`，及 Analyzer/Observer 是否只调用一次；不得为处理生命周期通知而重复账户采样。
- 加“固定时钟先结束但尚有结算”“动态源先结束但固定时钟继续”“全部无活动且仍有未提交尾部”的反例。

### P0-07：`order_cutoff_at` 后开仓/平仓规则与 net/dual_side 的校验没有完整落到下单链

**计划位置**：5.1、5.2、6.2、AC52-12/13。

**当前源码事实**：

- `Strategy.buy/sell` 把字符串直接交给固定 `getdatabyname`，动态模式若沿用该函数必须在调用前拒绝，而非等查询 KeyError（`backtrader/strategy.py:3986-4004`）。
- `close()` 支持净持仓和 dual_side 两条腿，后者需要 `position_side`。
- Broker `check_submitted` 通过 `Position.pseudoupdate` 区分 opened/closed；但这是 net 语义，不等于 `info.offset=close` 已阻止开仓，也没有最后交易状态检查。
- dual_side 另有方向/offset 合法性检查和剩余腿数量检查（`backtrader/position.py:88-127`、`backtrader/brokers/bbroker.py:734-745`）。

**问题**：文本允许截止后显式配置“只减仓平仓单”，但未冻结 net 模式下如何证明整单只减仓、部分成交后新价导致剩余部分是否仍可执行、反转是否拆成两次投影、以及 dual_side 中 `position_side/offset` 的必填条件。若只限制 Strategy API，自定义 Broker 调用或 bracket 子单仍可能绕过。

**必须修改**：在 Broker 提交准入层定义唯一校验器，输入至少包括状态、方向、净/双边腿、数量、offset、parent/OCO 关系和截止时间。拒绝发生在提交前且仍生成一致的拒绝通知；覆盖 cutoff 前后、last_trade_at 等号、已有 Partial、撤单重试和待激活子单。

---

## 3. 重要问题（P1：应在 R0/R1 修正，否则测试成本高但结论仍不完整）

### P1-01：固定标的回填历史的合同需要具体值协议

计划允许动态指标依赖固定标的，并要求回补时取对应历史时点值，不能取当前值。当前 `exactbars=1` 的固定 Feed 只有 QBuffer 窗口，历史可能已被淘汰；固定指标 `_next` 又会由 `LineIterator._next` 按 owner 列表推进（`backtrader/lineiterator.py:1996-1999`）。需要明确：

- 固定依赖是否要求预加载/独立有界值历史；
- 若禁止 `preload=True`，哪些固定历史能被合法访问；
- 动态 scope 推进是否让固定指标再次 `_next`；
- 同刻但动态源无新 bar 时，依赖固定源新 bar 的指标是否推进；
- 过期值允许估值时，新订单仍禁止成交的检查由哪个字段提供。

建议把“时间戳、bar 序号、源代际、值”绑定为只读依赖快照，并拒绝无法提供对应历史时点的依赖，不用“尽量复用 LinesCoupler”代替能力检查。

### P1-02：封存壳的“身份保留”与“完全回收”需要区分对象身份和稳定业务身份

计划 6.3 一方面要求保持 `id(data)` 不变供外部旧 Order 使用，另一方面又要求框架不持有壳。这个方向可行，但需补：

- `_ArchivedLinesSentinel` 的 `__len__/array/forward/rewind/home/date2num/num2date` 行为；
- `order.data.close`、`order.data.close[0]`、`order.data.array`、`data.datetime.date()` 和 `Trade.open_datetime/close_datetime` 是否失败；
- 已归档订单只读 `status/ref/created/executed` 与不可再撮合之间的边界；
- `order.data` 业务身份保留，不应等同于允许 Broker 继续以该对象为键匹配。

建议为“历史可读字段”和“已终止行情字段”分列白名单/失败清单，避免封存后 `Trade.update` 等路径捕获异常并悄悄写入 0 时间。

### P1-03：活跃持仓索引与清理不能破坏 defaultdict 兼容行为

`BackBroker.getposition` 对不存在 data 会创建零 Position（`backtrader/brokers/bbroker.py:1255-1271`），`_sync_net_position` 会同时触碰三个仓位容器（677-695），而普通 `_get_value` 有 `for pos in positions.values()` 的零仓早退扫描（1156-1174）。计划需要说明：

- 清理后历史查询再访问旧 data 是返回临时零仓还是明确 Archived 错误；
- 活跃索引更新是在 `_execute` 完成时还是 `Broker.next` 末尾；
- `_no_open_positions`、dual_side 的 `positions/long_positions/short_positions`、`d_credit` 同步时机；
- 普通静态归档模式未退市 Feed 的零仓键是否保留；
- `get_cached_report_state` 是否会重建所有已清理键。

若不定义，解决 O(N) 的同时很容易破坏现有 `getposition` 语义。

### P1-04：Observer/Analyzer 支持清单不能仅靠类名拒绝，且需规定配置上下文

计划允许保留部分账户级 Observer，但默认 `stdstats=True` 会同时加 Broker、BuySell 和 Trades/DataTrades（`backtrader/_cerebro/execution.py:507-520`）。其中：

- `BuySell` 读 `_orderspending`，但 dynamic data 不可能是默认 `self.data`；
- `Trades/DataTrades` 读 `_tradespending`，DataTrades 又固定 `dataN`；
- `TradeLogger` 有多组缓存和每步 `self._owner.datas` 扫描，即使设置 `max_file_bytes/report_max_records`，也没有自动获得动态生命周期语义。

因此应给出**实例能力声明**，至少含 `dynamic_data_events`、`bounded_state`、`requires_pending_order_history`、`uses_fixed_data_aliases`、`account_clock_only`，并在 `_prepare_run` 前检查。推荐本轮默认仅支持明确的账户级观察器及事件 sink；文件型 TradeLogger 不因有文件轮转参数就被视为内存完整。

另外，TimeReturn/Returns/DrawDown/SharpeRatio 本身会持有完整收益/回撤字典或嵌套 TimeReturn 历史，并非全部天然有界。可以允许它们用于小样本，但若纳入 B4–B6“保留已适配账户统计”，须给上限或只保留聚合指标，不能只检查对象数量。

### P1-05：`TradeAnalyzer` 的辅助集合也要纳入有界归档

当前 `TradeAnalyzer` 保留 `_closed_buckets`、`_unknown_trade_refs` 等按 `trade.ref` 累积的集合（`backtrader/analyzers/tradeanalyzer.py:134-136`、169-172、198-205）。计划总清理清单只写“适配后的 TradeAnalyzer”，不够可测试。R0 应规定：

- 哪些字段改为聚合；
- 费用修正晚到时按稳定 `trade_instance_id` 查 SQLite，还是明确不支持；
- 最终 `get_analysis` 的返回结构与旧模式如何配对；
- 不再允许把任意自定义 Analyzer 的内部引用图默认为有界。

### P1-06：历史 `order.info` 的整数/浮点精确区分与 JSON 兼容承诺有歧义

JSON 数值在通用解析层并不天然保留 `1` 与 `1.0` 的类型，Python 大整数也可能超出其他读取方的精确范围。计划一方面写 JSON 兼容，另一方面要求精确区分 int/float。建议冻结为带类型标签的 canonical value schema，例如明确 `{"type":"int","value":"..."}` / `{"type":"float","hex":"..."}`，并规定：

- 非有限浮点是否允许；
- 字典键只能是字符串；
- 嵌套深度、总字节和容器项数；
- -0.0、NaN/Infinity、整数上下界；
- 禁止隐式 `str()` 或 `repr()`；
- 同一输入二次编码的字节一致性和冲突检测。

### P1-07：SQLite 的 WAL/NORMAL 是进程内持久合同，不应暗示崩溃持久性

计划已经排除崩溃恢复，这很好，但还应补充：

- `synchronous=NORMAL + WAL` 只按本轮“同一进程、事务提交成功”口径解释，不能称电源故障 durable；
- 数据库与 `-wal` 是同一运行产物，跨进程打开前需处理 checkpoint/关闭状态；
- 独立只读 `HistoryReader` 使用 SQLite 只读 URI/不可变快照策略需区分 WAL 仍存在时的可见性；
- 数据库文件、WAL、索引和临时存储的磁盘上限或至少资源报告；
- 查询缓存 ≤32 MiB、SQLite cache_size=-65536 只是配置目标，仍需实际测量页缓存和连接状态；
- `last_committed_seq` 与 run 状态 `INCOMPLETE` 的读取位置需固定，不能只存在异常消息。

### P1-08：`order.ref` / `Trade.ref` 的运行内隔离与历史身份要冻结

当前两类 ref 都来自模块级 `itertools.count`（`backtrader/order.py:526`、616；`backtrader/trade.py:192-246`），`Order` 又按 ref 实现相等/哈希（`backtrader/order.py:823-831`）。计划虽以 `run_id + order_ref` 归档，但仍需说明：

- 同一 Cerebro 实例重复 `run()` 时是否开启新 `run_id`；
- 同一进程内多个 Cerebro 的顺序/并发运行是否允许；
- 已归档订单被外部保留、后续新订单使用新 ref 时如何证明不串身份；
- `Trade.ref` 是进程内唯一还是每运行分配，如何转换为持久 `trade_instance_id`；
- dual_side 下 `(tradeid, position_side)` 如何与 `trade_instance_id` 共同索引；
- 同一运行的只读快照是否需要保存计数器高水位，供调试或未来恢复使用。

本轮不支持崩溃恢复不等于可以省略运行内身份合同。至少加“两个实例/重复运行/外部保留旧单/相同 tradeid 重开”的反例。

### P1-09：目录内存预算要定义测量边界和典型字段规模

128 MiB / 100,000 合约是明确的预算，但如果 Python `__slots__` 对象仍持有多个 datetime、时区、日历、规则引用、路径和分片位置，单个对象很容易超过预算。这里无需在评审阶段断言一定不可行，但 R1 必须在编码前做 100、10,000、100,000 三档原型，并明确：

- 是统计增量 RSS、`tracemalloc`、递归 sizeof 还是组合；
- 是否包含字符串、ID 字典、代码索引、活动桶、堆、源定位符、版本和日历引用；
- 场内代码长度、路径长度和分片数；
- 是否允许 SQLite 目录后端以及它的 64 MiB 页缓存是否另计；
- 峰值 O(N) 排序临时内存是否算在目录常驻预算外。

建议 R0 先冻结统一的 `N`、字段长度和量测方法，避免后期通过缩小输入字段让预算“达标”。

---

## 4. 验收与基准专项评审

### 4.1 已核对的确定性数值

| 项目 | 复核结果 | 结论 |
|---|---:|---|
| 2016-01-04 至 2025-12-31（含首尾）周一至周五 | 2,608 个 session | 与 B2 一致 |
| 第 2,500 个 session | 2025-08-01 | 尾部安排可实现 |
| 第 2,501 个 session | 2025-08-04 | 尾部安排可实现 |
| 第 2,524 个 session | 2025-09-04 | 尾部安排可实现 |
| B2 合约数 | 2,500 × 40 = 100,000 | 一致 |
| B2 合约 bar 数 | 100,000 × 25 = 2,500,000 | 一致 |
| B3 合约数 | 16 × 200 = 3,200 | 一致 |
| B3 合约 bar 数 | 3,200 × 5 × 240 = 3,840,000 | 一致 |
| B4 百万单通知数 | 3Q = 3,000,000 | 与定义一致 |
| B5 执行片段数 | 2 × 100,000 = 200,000 | 与定义一致 |
| B6 订单数 | 10,000 × 3 + 10,000 × 2 = 50,000 | 与定义一致 |

这些只证明计划算术自洽，不证明功能、内存或吞吐通过。

### 4.2 B4 的佣金配置有隐藏歧义

当前 `CommInfoBase` 在未给 `commtype/margin` 时会进入 `COMM_PERC`（`backtrader/comminfo.py:146-173`）。实际调用结果：

- 未指定佣金类型、价格 100、数量 1：`commission=0.01` 恰好得到费用 0.01；
- 固定每笔模式、价格 100、数量 1：也得到 0.01；
- 价格变为 200 时，默认百分比费用为 0.02，固定费用仍为 0.01。

因此 B4 的固定价格会让错误配置与目标结果偶然一致。必须显式写 `commtype=COMM_FIXED, stocklike=True, mult=1`，并加一个价格不同的经济小样本或检查实际 `comminfo` 参数。否则“百万单累计费用正确”并不能证明配置语义正确。

### 4.3 B4 的零价格变动不能发现全部经济方向错误

OHLC 全为 100、交替 1 单位买卖，在标准股票式模型中每笔平仓价格差为零。若只核对最终净仓和费用，部分错误的 opened/closed 方向、错误持仓均价路径或错误 gross PnL 可能被掩盖。应另加小样本价格序列，覆盖：

- 多头盈利/亏损；
- 空头盈利/亏损；
- 部分平仓；
- 反转；
- 同 tradeid 重开；
- 开仓/平仓费用不同；
- 结算前后保证金和现金的独立分项。

B4 仍保留为内存压力基准，但不要让它兼任全部经济正确性证明。

### 4.4 B5 需要冻结 filler 精确语义，并考虑超长基准的切分运行

计划已规定每 bar 只成交 1 单位、至少 200,004 根 bar，但应进一步冻结：

- filler 对 price、ago 和订单剩余量的输入；
- 第一次 Market 单不能在创建同 bar 成交的现有语义；
- 卖单在买单终态通知可读后才提交；
- 现金检查不是一次预扣全部后重复扣费；
- 部分成交期间 `order.executed.remsize`、Trade 累计数量和归档查询始终一致；
- 200,000 个 bar 在 `tradehistory=True/False` 下的独立进程身份。

建议 B5 先做 2 单 × 少量片段的全量逐字段配对，再做 20 万片段；否则规模失败很难定位是 ring、trade history 还是账本。

### 4.5 B6 的正常完成与收尾反例应分开

`BackBroker._ococheck` 只 `pop` `_ocol`，`_ocos` 的数字映射确实可能持续留存（`backtrader/brokers/bbroker.py:1479-1513`）。`_bracketize` 在部分路径删除 `_pchildren`，但还要覆盖撤单、拒绝、父单部分成交和到期收尾。

B6 除 50,000 正常订单外，应保留小规模：

- 父单未成交被撤；
- 父单部分成交；
- 子单待激活；
- OCO 同刻触发；
- `last_trade_at` 整组统一收尾；
- 归档中某一组 COMMIT 失败后重试；
- 历史仍可查 parent/children/OCO，而运行映射已清理。

### 4.6 B1 的“稳态比值”需要可复现统计定义

计划给 1.20 / 1.25 门槛，但还应固定：

- 预热范围与正式测量窗口的索引；
- 三轮配对的配对方式、是否取每次中位数再求比；
- p95 比值是逐样本比值还是分布比；
- 冷读/热读与文件系统缓存；
- 进程树 RSS 的采样频率和进程退出前最后样本；
- 机器最小可用内存/磁盘空间、运行超时和失败保留策略。

否则同为 B1 PASS，换一组采样或比值计算方式就可能改变结论。

### 4.7 规模验收需要磁盘/时间预算和失败降级，但不能事后降门槛

百万单 × 两种 tradehistory、完整流式导出、每种 ≥100 次分页，加上 B2/B3/B5/B6，I/O 和运行时间会是主要工程成本。建议 R0 写入：

- 每 profile 最大允许时间、最小临时磁盘、清理策略；
- SQLite 文件、WAL、导出文件的分开统计；
- 每阶段可独立续跑的唯一入口参数；
- 失败时保留日志与最后提交水位，禁止只重跑最终成功段掩盖失败；
- 先 B0/小 B4/B5/B6，再完整规模；任何“缩减样本通过”均标为 smoke，不代替 AC52-33/34。

这不是降低验收，而是避免最终只能得到一次不可复现的大任务输出。

---

## 5. 对实施轮次的重排建议

当前 R0–R5 分工方向合理，但 R3 同时承担经济结算、订单/Trade 投影、滑窗、SQLite、分页和封存回收，跨度过大。建议保持轮次编号可追踪，同时把 R0/R3 拆成明确出口。

### R0：只冻结合同与可执行反例

必须先完成：

1. 记录真实 HEAD、工作树补丁身份、计划和测试文件指纹。
2. 冻结 API 与“不新增 Cerebro 描述符/星号导出”的既有测试门禁。
3. 冻结主循环逐方法时序，明确 quicknotify 两种模式。
4. 冻结归档事件身份、序号、快照、消费水位、事务边界和失败重试。
5. 冻结 SettlementEvent 与闭合 Trade 投影。
6. 冻结 cutoff/last_trade_at 的 Broker 准入规则。
7. 用最小 fixture 证明现有 200 单留存、共享参数、TradeHistory 引用、`_ocos` 和 `_fee_correction_trades` 基线。
8. 冻结佣金类型、非零盈亏账本、时间时区和 B0–B6 运行预算。

**R0 不通过时，不应写生产实现。**

### R1：目录与惰性源，但先用小型真实文件证明无读取

除原范围外，增加：

- InstrumentCatalog ID/排序/内存原型；
- 日历适配器与固定时钟 EOF 规则；
- 单文件、分片偏移的 reader 定位一致性；
- 文件损坏、缺文件、字节偏移落在行中、跨分片边界的反例；
- 未激活 factory/open/read 均为零。

### R2：先做“单动态 Feed + 一个固定 Feed”的最小纵切片

不要一开始就支持任意普通 Indicator 图。最小切片应包含：

- 一个晚激活动态 Feed；
- SMA/EMA、一个递归指标、一个 LineActions；
- 一个有界固定标的依赖；
- 无新 bar、短寿命和纯生命周期事件；
- 固定 Feed QBuffer 不被重置；
- 快路径确实禁用；
- 与静态逐 bar 小样本对齐。

最小切片通过后，再扩大普通 Indicator 支持清单。

### R3A：先做固定 Feed 的订单历史归档，不引入动态退市

这能独立验证 B4/B5/B6 的核心价值：

- 事件快照与回调对象隔离；
- `_BoundedExBitRing`；
- 开放 Trade 增量历史；
- 费用修正、bracket/OCO；
- SQLite 事务与运行中查询；
- 归档开/关正常交易完全配对。

这一步通过后，才证明“终态订单不必等 Feed 退市”可落地。

### R3B：再引入动态退出和现金结算

- cutoff、last_trade_at 最终 Close；
- GTC/GTD、Limit/Stop、bracket/OCO 确定性终态；
- net/dual_side 活跃持仓索引；
- 结算投影到 Strategy Trade 与通知；
- 两层封存与框架强引用归零；
- 运行中查询和合约退出使用同一事务/事件水位。

### R4/R5：正确性、兼容与规模

保留原计划要求，但必须先用小样本证明语义，再运行完整 B0–B6。对 wheel 外安装，新增子包应有 `__init__.py` 并由 `find_packages`/`pyproject.toml` 的 `backtrader.*` 自动纳入；不能只检查源码导入。

---

## 6. 建议补充的 R0 最小反例清单

| 编号 | 反例 | 必须观察到的结果 |
|---|---|---|
| C01 | 单固定 Feed + 动态 universe | 不走 `data0_direct_load` / `_fast_simple_next` |
| C02 | 动态 Feed 未激活 | factory/open/read=0；目录查询不建 Feed |
| C03 | 动态 Feed 首次激活 | 所有相关 Line 已进入预期 QBuffer，固定源窗口不被重置 |
| C04 | 固定源先 EOF，仍有未来结算 | 结算按合同处理，不伪造成交，不提前报完整成功 |
| C05 | 纯生命周期事件、无动态新 bar | 通知一次；账户 Analyzer/Observer 不重复推进 |
| C06 | `quicknotify=False` 的 Partial→Completed | 投影/通知顺序与静态一致；旧片段按水位归档 |
| C07 | `quicknotify=True` 的同序列 | 回调时点与静态一致；不因 sink 而延迟/重复 |
| C08 | 用户保留原 Order | 归档不影响可读历史字段；旧行情访问明确失败；无框架反向引用 |
| C09 | 订单已终态但通知未消费 | 不清理原对象，不裁剪 exbits |
| C10 | 长 Partial 单 | 已提交旧片段裁剪；`iterpending` 不丢不重不移位 |
| C11 | 开放 Trade | 已消费历史可裁剪，但均价、数量、费用、后续平仓仍精确 |
| C12 | 同 tradeid 平仓后再开 | 新 trade_instance_id，不覆盖旧 Trade |
| C13 | OCO/bracket 完成 | `_ocos/_ocol/_pchildren/_toactivate` 按活动需要归零；历史关系仍可查 |
| C14 | cutoff 后新开仓 | Broker 准入拒绝并通知；无成交 |
| C15 | cutoff 后只减仓 | 仅允许明确减风险数量；反转部分不得变成新开仓 |
| C16 | 最后可交易 bar 的 Close | 本 bar 按合同完成；无需不存在的下一 bar |
| C17 | GTC/未到期 GTD 跨最后交易时刻 | 阶段 4 终态通知；不滞留 pending |
| C18 | 期权多头现金结算 | 现金、Position、Trade、费用和结算事件一致 |
| C19 | 期权空头现金结算 | 保证金释放且无双计；dual_side 对应腿归零 |
| C20 | 重复结算同内容/冲突内容 | 同内容幂等；冲突失败；均不重复经济影响 |
| C21 | SQLite 提交前故障 | 原对象不释放；last_committed_seq 准确；INCOMPLETE |
| C22 | 同一事件从 LIVE→PENDING→DURABLE | 分页合并去重；snapshot_seq 固定；不漏不重 |
| C23 | 查询期间继续交易 | 老游标不受新提交影响；交易结果不被查询改变 |
| C24 | HistoryReader 新进程 | 不创建 Cerebro/Feed/Strategy；能跨早中尾完整分页 |
| C25 | 默认百分比 vs 固定费用 | 价格 200 时可区分；B4 固定费用配置被实际核验 |

---

## 7. 可保留的主要验收门槛与需要补充的解释

| 现有门槛 | 评价 | 建议 |
|---|---|---|
| 100,000 目录 ≤128 MiB | 合理但必须统一测量口径 | 增加字段规模、索引与临时 O(N) 峰值说明 |
| B2/B3 RSS ≤2 GiB | 可作为明确工程目标 | 报告完整进程树、WAL/查询峰值；未测前不称可达到 |
| B1 中位数比值 ≤1.20、p95 ≤1.25 | 有门禁价值 | 冻结三轮配对及 p95 计算方法 |
| 待收尾/依赖保留 ≤128 | 能防止 DRAINING 无限积累 | 超限失败原因需可查询并归档 |
| 单文件句柄预算 / 分片句柄 ≤64 | 与真实读取目标匹配 | 需固定 Feed、写入端和临时句柄是否计入 |
| 写入批次 ≤1,024 条或 4 MiB | 明确 | “达到上限同步排空”须防回调重入产生新工作 |
| 待写 ≤8,192 条或 32 MiB | 明确 | 需含序列化中间值，不能仅数 Order |
| 通知对象 ≤4,096 | 有上限意识 | 按原单/通知/回调视图分别计数，外部引用单列 |
| exbits + TradeHistory ≤8,192 且 32 MiB | 必要 | 加 ring 的最小安全水位反例，不能只断言长度 |
| SQLite 页缓存 ≤64 MiB | 合理配置目标 | 验证连接实际配置与测量，不把 cache_size 当 RSS 证明 |
| 查询页 ≤1,000、Python 缓存 ≤32 MiB | 合理 | 固定快照、导出不物化；HistoryReader 不持运行对象 |
| 稳态 RSS 增长 ≤max(64 MiB, 20%) | 有防泄漏价值 | 区间、缓存状态、Python 对象存量与 weakref 必须一起解释 |

总体看，门槛已经足够具体，短板不在“再加更多数字”，而在**合同闭合、采样定义与可证伪性**。

---

## 8. 文档表达与治理上的小改进

1. 当前 457 行的单文档覆盖两个大型主题，建议正文保留总纲，把“动态 Data 合同”和“订单历史归档合同”拆为本目录两个设计附录；但这不是本次阻塞条件，不能借拆文档回避问题。
2. 在首页结论处明确：当前是计划评审，非实现；建议状态为 `PLAN_CONDITIONAL / R0_REWORK_REQUIRED`，不要沿用普通 `PLANNED` 让人误以为可直接施工。
3. 为每条 P0 增加负责的 R0 出口和测试 ID，避免 AC 最后才统一发现冲突。
4. 所有“严格 100% 不变”“绝不”“全部”等措辞，应对应具体事件/字段集合；未支持的自定义行为明确拒绝，而不是暗示整个 Backtrader 生态自动兼容。
5. 统一 `Data`、`Feed`、`instrument_id`、`order_ref`、`tradeid`、`trade_instance_id` 的命名和作用域。特别是 net/dual_side 下 `trade_key_from_order` 可返回 `(tradeid, position_side)`，历史字段不能只保存裸 `tradeid`。
6. 保留“本计划不授权发布、推送或实盘操作”的边界；本次也未修改生产源码。

---

## 9. 最终评审意见

### 结论

**方向同意，合同需修订后再全面实施。**

- **可立即继续**：R0 的合同冻结、基线复现、测试 fixture、目录/reader 原型。
- **暂缓**：R1–R5 的完整生产改造和大规模基准投入，直到 P0-01～P0-07 有可执行反例和明确实现边界。
- **优先顺序**：先通知/归档事务与固定 Feed 的 B4/B5 小样本，再动态退出与结算，最后百万单/十万合约；不要反过来先写目录与十万文件，再发现交易历史语义无法配对。
- **验收原则不变**：源码审查不等于功能完成，smoke 不等于规模通过，RSS 下降不等于引用释放，SQLite 入队不等于提交，最终收益相等不等于逐事件相等。

若只保留一句最重要的话：

> 本迭代的关键不是“何时 new/del 一个 Feed”，而是让动态生命周期、Broker 经济事实、Strategy Trade 投影、通知消费和持久历史在同一个可证明的事件事务里保持一致；这一点在 R0 闭合后，后续规模优化才有可靠基础。

---

## 10. 本次核查所用的主要源码入口

以下仅列本次实际核查的直接代码入口，便于复核，不表示这些文件已通过本迭代测试：

- `backtrader/cerebro.py`
- `backtrader/_cerebro/execution.py`
- `backtrader/_cerebro/runnext.py`
- `backtrader/_cerebro/notifications.py`
- `backtrader/_cerebro/registry.py`
- `backtrader/feed.py`
- `backtrader/feeds/pandafeed.py`
- `backtrader/strategy.py`
- `backtrader/lineiterator.py`
- `backtrader/linebuffer.py`
- `backtrader/lineseries.py`
- `backtrader/broker.py`
- `backtrader/brokers/bbroker.py`
- `backtrader/order.py`
- `backtrader/position.py`
- `backtrader/trade.py`
- `backtrader/comminfo.py`
- `backtrader/commissions/option_premium.py`
- `backtrader/utils/trade_economics.py`
- `backtrader/analyzer.py`
- `backtrader/analyzers/tradeanalyzer.py`
- `backtrader/analyzers/timereturn.py`
- `backtrader/analyzers/returns.py`
- `backtrader/analyzers/drawdown.py`
- `backtrader/analyzers/sharpe.py`
- `backtrader/analyzers/positions.py`
- `backtrader/observers/broker.py`
- `backtrader/observers/buysell.py`
- `backtrader/observers/trades.py`
- `backtrader/observers/trade_logger.py`
- `backtrader/tradingcal.py`
- `backtrader/futures/calendar.py`
- `backtrader/research/sink.py`
- `tests/unit/core/test_cerebro_iter28_compatibility.py`
- `tests/unit/core/test_qbuffer_minbuffer_retention.py`
- `Makefile`
- `setup.py`
- `pyproject.toml`
