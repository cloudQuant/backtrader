# 迭代52（动态 Data 生命周期管理）评审文档 — mimo

评审日期：**2026-12-09**。评审对象：[迭代计划.md](./迭代计划.md)（v1.2，2026-12-09）。

## 评审范围与方法

- 仅依据本目录 `迭代计划.md` 与仓库对应源码进行评审；按评审要求，**未查阅本目录及其他位置的任何既有评审文档**。
- 源码核对基线：当前 `dev` 工作区 `HEAD=301da2d53`（计划声明的 v1.2 复核基线为 `8cc8f14c7`，初版基线为 `dd33dd1d1`，两者均以 `git show` 对照核验）。
- 方法：①逐项复核计划第 2 节源码核查表及正文引用的代码事实；②检查合同内部一致性（状态机、阶段顺序、AC 矩阵、基准算术）；③评估可执行性、风险集中点与验收覆盖度。本评审不修改计划，只提出意见。

## 一、总体结论

**计划质量高，源码事实核对基本全部成立，设计对已知实现陷阱有明确防护；不构成方向性反对。** 建议按第四节 P1 项做一轮小修订（重点：R3 拆分、WARMING 下单语义、exactbars 与优化模式的拒绝矩阵）后进入 R0 合同冻结。P2 项可在 R0 一并落定。

体量判断：本计划同时覆盖动态 Data 生命周期与订单历史有界归档两大特性（v1.1 起合并），共 34 项 AC、B0–B6 七档规模基准。两特性共享"封存/归档/释放"钩点，合并规划可以理解，但实施风险高度集中于 R3（见 P1-1）。

## 二、源码事实核对结果

对计划第 2 节核查表及关键正文声明逐项核对（符号级引用全部准确，仅行号存在漂移，见 P1-2）：

| 计划声明 | 核对结果 |
|---|---|
| `Cerebro` 类级 `ParameterDescriptor` 恰 19 个，被回归测试锁定 | **成立**。`cerebro.py` 425–461 行共 19 个描述符；`test_cerebro_iter28_compatibility.py:110-111` 断言数量恰为 19 且与冻结基线逐名相等，另有公开方法签名冻结用例 |
| `test_cerebro_iter28_compatibility.py` 同时锁定 `from backtrader.cerebro import *` 导出面 | **成立**。`cerebro.py:38` 起的注释即记载该星号导出冻结约束 |
| 单固定标的极速短路：`_runnext` 的 `data0_direct_load` 与 `Strategy._fast_simple_next` | **成立**（行号漂移）。现位于 `runnext.py:659–722、1191–1207`（`data0_direct_load` 及 `single_runstrat._next_fast_simple_direct_clock` 分支）、`strategy.py:1732、1764、2018–2037` |
| `BackBroker._execute` 对定义了 `getpremiumvalue` 的 CommInfo 无条件拒绝空头开仓 | **成立**（行号漂移）。`bbroker.py:1763–1767` 与 `1988–1992` 两处 `opened < 0 and callable(getattr(comminfo, "getpremiumvalue", None))` 硬拒，报错文案 `option seller margin reservation unavailable` 与计划一致；`commissions/option_premium.py:467` 定义 `getpremiumvalue` |
| `OrderData.exbits` 浅拷贝共享、`p1/p2` 以 `len(exbits)` 为界的消费语义 | **成立**。`order.py:259`（`exbits: deque`）、`356`（`addbit`）、`388–403`（`iterpending` 以 `islice(p1,p2)`、`markpending` 令 `p1,p2 = p2, len(exbits)`）、`406`（`clone`）；`Order.__getattr__`（`order.py:543`）代理到 `p`，即 `order.data` → `p.data` |
| `TradeHistory` 强引用 `Order` | **成立**。`trade.py:106-108` `doupdate` 写入 `self.event.order = order`；`trade.py:268、476` 维护 `self.history` 列表 |
| `_fee_correction_trades` / `_fee_corrections_applied` 按 `order.ref` 留存 | **成立**。`strategy.py:3249–3283` |
| `Strategy.clear()` 把 `_orderspending` 并入 `_orders` 长期留存 | **成立**。`strategy.py:2244–2249` |
| OCO `_ocos` 为整数 `ref → leader_ref` 映射并持续累计 | **成立**。`bbroker.py:372、1499–1511`（`_ocoize` 只按键追加，无清理路径） |
| 双边持仓 `long_positions` / `short_positions` / `d_credit` | **成立**。`bbroker.py:376、400–401` 及估值遍历（如 `701、1010、1278` 行的多容器并集扫描） |
| 跨源 `addbinding` 在共享 `LineBuffer.bindings` 留正向引用，`minbuffer` 影响窗口 | **成立**。`linebuffer.py:340`（`self.bindings = []`）、`586`（`minbuffer`）、`1114`（`addbinding`），且 `backward`/`forward` 赋值路径逐 binding 传播（`845–902`） |
| `research.CsvSink` 全量内存收集 | **成立**。`research/sink.py:242` `CsvSink(MemorySink)`，类文档自述"Both sinks need the complete panel in memory" |
| `stdstats=True` 挂载 Broker/BuySell/Trades/DataTrades | **成立**。`_cerebro/execution.py:338`（`_prepare_run`）、`507–520` |
| 既有日历基础设施可衔接 | **成立**。`tradingcal.py:54` `TradingCalendarBase`、`futures/calendar.py:309` `ExchangeSessionCalendar` |
| 计划 §2 补充诊断的 200 单 → 800 个 Order 等数字 | **未复现**（本评审未运行诊断）；从 `bbroker.py:1375`（`self.orders.append`）等持有点看结论方向可信。同意计划安排：R0 必须先将其固化为可复现基线用例 |

## 三、计划优点（经核对确认）

1. **冻结门禁处理正确**：不新增 `Cerebro` 描述符、改用 `add_dynamic_universe` / `configure_history_policy` 显式方法（与 `add_live_bar_cohort` 同模式），并注意到 `cerebro.py` 内部新导入须用 `_` 前缀私有别名，是唯一不破坏 iter28 门禁的正确做法。
2. **不放宽既有安全约束**：另立不带 `getpremiumvalue` 钩子的 `BacktestOptionCommInfo` 而不是松动 `bbroker` 对空头开仓的硬拒，边界划得干净，且明确"现金结算模型不代表交易所规则全集"。
3. **抓到了真实且微妙的实现陷阱**：`exbits` 裁剪后 `p1/p2` 错位（故设 `_BoundedExBitRing` 的绝对序号 + `base_offset` 且禁止裁剪越过未消费水位，这与 `markpending` 现行不变式精确对应）；`last_trade_at` 终结 bar 上 `Order.Close` 不能等不存在的下一根 bar；`_ocos` 纯数字映射泄漏；共享固定标的 `bindings` 死绑定锁死与 `minbuffer` 缩窗风险；`order.ref -> Trade` 引用链泄漏。清理清单与源码持有点逐项对得上（见第二节）。
4. **时间与信息边界成熟**：`known_at`/`effective_at` 区分、EOF ≠ 经济到期、缺行情不伪造 bar、不按陈旧报价撮合、目录离线建立不授予未来信息使用权。
5. **失败语义与仓库 fail-closed 约定一致**：未 `COMMIT` 不释放原记录、失败标 `INCOMPLETE`、`runstop()` 不伪造终态、不兼容组合在打开行情源前拒绝、不静默回退。
6. **验收与基准设计诚实**：合成日历明示不冒充真实数据；B2 算术自洽（2,608 session = 2,500 上市 + 24 尾部 + 88 空闲活动集；峰值并发 40×25 = 1,000；100,000×25 = 2,500,000 bar）；B4（Q 单/3Q 通知/Q/2 闭合 Trade/费用 Q×0.01）、B5（2×100,000 片段、≥200,004 bar）、B6（3×10,000+2×10,000 = 50,000 单）计数均自洽；明确区分"诊断/审查/smoke 不构成完成结论"。

## 四、问题与风险清单

### P1（建议修订计划后进入 R0）

- **P1-1 R3 轮次体量过大，是全迭代最大风险单点。** R3 同时交付：订单/持仓终态收尾、`last_trade_at` 的 `Close`/挂单收尾、`BacktestOptionCommInfo` 现金结算、活跃持仓索引与零仓清理、`_BoundedExBitRing`、`_fee_correction_trades`/`_ocos`/bracket 清理、SQLite WAL 归档、统一分页查询，横跨 `bbroker.py`/`order.py`/`trade.py`/`strategy.py`/`analyzer.py` 与两个新子包，退出条件一次性压上 AC52-12–17、27–31 共 11 项。任一环节失败会同时阻塞经济正确性与内存合同两条线。建议拆为 R3a（经济退出与收尾撮合）、R3b（引用清理与滑窗）、R3c（SQLite 归档与查询），或至少在计划中写明这 11 项 AC 的分批验收顺序，允许分批提交。
- **P1-2 行号引用全部漂移。** §2 表中 `runnext.py` 424–526、`strategy.py` 1357–1381、`bbroker.py` 697–705/839–847 三处行号，在计划声明的 `8cc8f14c7`、初版基线 `dd33dd1d1` 与当前 `HEAD 301da2d53` 上**均不匹配**（实际位置见第二节表）。符号级引用全部正确，建议删除行号或改为符号引用，防止实施者按行号改错位置。
- **P1-3 WARMING 合约的下单语义未定义。** `active_datas` 定义为"已上市、预热完成、允许新交易"，§5.2.3 只定义了 `order_cutoff_at` 后拒新开仓；但策略显式持有 WARMING 合约的 data 对象并调用 `buy/sell/close(data=...)` 时行为未写明。建议明确：WARMING 期拒单并给明确错误（与 `active_datas` 语义一致），或定义预热期成交语义；并补入 AC52-12 正反例（现仅覆盖"过期 Data 引用拒单"）。
- **P1-4 动态模式对 `exactbars` 的要求不明确。** §3.2 与 §4.2 示例均按 `exactbars=1` 写，但未声明动态模式是否强制该值或对其归一化/拒绝其余值。`exactbars=0/False`（默认）下 Line 无界保留与封存瘦身协议直接冲突，须在启动前能力检查中定死。
- **P1-5 既有 `tradehistory` 参数与 `history_policy` 的交互未定义。** §6.4.2 以 `tradehistory` 开关决定 `TradeHistory` 明细归档，B4/B5 的"开/关各三档"用的也是既有 `Cerebro(tradehistory=...)` 描述符。需一句话定死：`history_policy` 启用而用户未设 `tradehistory` 时，自动开启、报错还是按缺省；避免两套开关交叉出四种语义。
- **P1-6 优化模式排除不完整。** §3.2 只排除"优化多进程"，`optstrategy`（单进程）、`optreturn=True`（返回剥离对象，与历史归档及运行对象图回收直接冲突）、`optdatas` 未列入拒绝矩阵，AC52-01 的拒绝清单同样缺失（`objcache` 已列）。建议三项显式列入并在打开行情源前拒绝。
- **P1-7 SQLite 并发与写入执行模型未定义。** §6.4.2 冻结了 PRAGMA 与批次上限，§9.3 提到"任何辅助线程/子进程"计入 RSS，但未定义：归档写入是事件边界同步执行还是后台线程；"写出超时"在同步 SQLite 写入下的具体语义（实际只有 `busy_timeout`/锁竞争超时）；跨进程 `HistoryReader` 在 WAL 上并发读时的 `busy_timeout`、读快照水位与写进程崩溃后的 WAL 恢复检查。AC52-31 覆盖失败面，正常并发读语义缺合同。

### P2（可在 R0 冻结合同时落定）

- **P2-1 能力矩阵遗漏三类既有组件**：`writer=True`（WriterFile 接收订单/交易通知，未列入 Observer/Analyzer 支持清单）、Feed 自定义 `filters`（封存协议会断开 `_filters`，但未说动态 Feed 是否允许 filters）、`quicknotify`（影响 B4"3Q 条通知"的预期计数）。建议纳入 AC52-01/02 的支持或拒绝清单。
- **P2-2 同一 Cerebro/catalog 重复 `run()` 的合同缺失**：`run_id` 分配、目录复用、历史库追加与状态隔离未说明（AC52-19 只覆盖"不同实例/运行不共享状态"）。
- **P2-3 `history.get_order(run_id, ...)` 的 `run_id` 获取途径未给出**（结果对象属性？运行句柄？），影响 API 可用性。
- **P2-4 `_BoundedExBitRing` 的框架内部迁移清单**：`OrderData` 现以 `self.exbits = deque()` 直接暴露（`order.py:259`）且支持 `len`/`[key]`/`islice`。计划对用户"非标自定义代码"报不支持是合理的，但应同时列出框架内所有直接访问 `exbits` 的调用点并在 R3 一次性迁移，避免框架自身读到截断残缺列表。
- **P2-5 B1 比值门槛对计时噪声敏感**：≤1.20/1.25 的中位数/p95 比值已有三轮配对交换顺序，建议再补每轮最短计时步数下限（如 ≥10,000 步），防止短区间噪声误判。
- **P2-6 两处"重复"语义需分术语**：§6.2/AC52-14 的"重复结算事件不重复记账"（经济事件幂等）与 §6.4.2 的"(run_id, event_seq) 幂等重试"（存储事件幂等）不是同一件事，建议 R0 合同用不同术语，避免实现混淆。
- **P2-7 §2 补充诊断数字（800 个 Order 等）本评审未独立复现**，按计划要求 R0 须先固化为可复现基线用例——同意该安排，此处如实标注核对边界。

## 五、逐节意见

- **§1 需求与完成定义**：8 条完成定义与后文 AC 映射完整（见第六节）；"从 datas 移除"的定义（受管活动集合与调度集合退出）清晰，且明确拒绝 `self.datas.remove()` 与改名复用，好。
- **§2 基线与缺口**：核查表与源码逐项吻合（第二节）；行号需刷新（P1-2）。"补充诊断说明现有问题、不是验收证据"的定性恰当。
- **§3 范围与兼容合同**：不支持清单覆盖面总体充分；缺 `optstrategy/optreturn/optdatas`（P1-6）、`writer`/`filters`/`quicknotify`（P2-1）。`stdstats` 的"有界约束 + 能力检查拒绝"处理比一刀切更合理。"旧容器在归档模式下不承诺无限保存、迁移到公开历史查询"的兼容口径清晰。
- **§4 数据结构与拟议接口**：四类集合划分合理；`self.datas/data0/data1` 保持固定集合语义的决策正确（不宣称旧策略零修改支持动态模式）；`InstrumentCatalog` 128 MiB 预算 + 字符串驻留/`__slots__`/SQLite 只读后端的实现路径可行。`select_active_data(...)` 语义欠定，建议 R0 冻结时给出过滤参数定义。
- **§5 生命周期与时钟**：状态机、`known_at/effective_at`、`last_trade_at` 的 `Close` 单与开放挂单收尾合同是计划最强的部分之一；同刻 6 阶段顺序与现有 `_runnext` 的"数据→broker→策略"骨架兼容。WARMING 下单语义缺口见 P1-3。
- **§6 集成**：指标作用域不进 `Strategy._lineiterators`、不触碰 `_user_minperiod`（对齐迭代 79）的隔离设计正确；双层封存协议对外部持单用户的诚实处理（行情访问抛 `ArchivedDataAccessError` 而不是返回旧价）是正确的失败方式；`_BoundedExBitRing` 不变式与现行 `markpending` 语义精确对应。缺口在写入执行模型（P1-7）与 `tradehistory` 交互（P1-5）。
- **§7 轮次**：R0 合同先行、核心路径 R1→R2→R3 串行归并的顺序正确；`cerebro.py`/`runnext.py` 不再膨胀、新逻辑入 `data_lifecycle/` 的边界要求与迭代 28 拆分原则一致。R3 需拆分（P1-1）。
- **§8 验收矩阵**：34 项 AC 与 8 条完成定义全覆盖（第六节）；"不能用聚合 PASS 覆盖未运行行"的纪律明确。建议补：WARMING 拒单正反例（P1-3）、优化模式拒绝（P1-6）各一条反例归属到 AC52-01/12。
- **§9 基准**：B0–B6 设计与门槛算术自洽；"合成日历不冒充真实数据""不虚构提速倍数""B1 不证明全合约运行"等限定语诚实。待补：B1 最短计时步数（P2-5）、并发读语义（P1-7）。
- **§10–11 交付与状态**：证据分级（PASS/FAIL/NOT_RUN/BLOCKED + INCOMPLETE）、wheel 仓外安装、指纹留存与仓库既有证据纪律一致；v1.2 仅计划修订、全部功能 NOT_RUN 的自我定性如实。

## 六、验收覆盖度检查（§1 目标 ↔ AC 映射）

| §1 目标 | 对应 AC | 结论 |
|---|---|---|
| 1 未激活合约零初始化/零读取 | AC52-04 | 覆盖 |
| 2 激活后建 Feed/指标并预热 | AC52-09、10 | 覆盖 |
| 3 调度只涉及活动对象 | AC52-07、23 | 覆盖（含全目录扫描计数为零） |
| 4 停止交易后收尾并释放 | AC52-12、13、15、16 | 覆盖 |
| 5 身份稳定、历史归属不变 | AC52-02、18、30 | 覆盖 |
| 6 基准与独立经济参考证明 | AC52-22、24，§8.1 | 覆盖 |
| 7 大量下单内存有界 | AC52-27、28、29、33 | 覆盖 |
| 8 完整历史可查询且不丢记录 | AC52-30、31、32、34 | 覆盖 |

缺口主要是语义空白（WARMING 下单、exactbars、优化模式、并发读）而非 AC 缺失，按 P1 项补定义并挂到既有 AC 即可。

## 七、结论

计划的源码事实基础扎实（13 项关键声明核对：11 项精确成立、2 项为行号漂移、诊断数字待 R0 复现），合同设计对本仓库最难缠的引用泄漏与边界语义均有明确且正确的处理方案，验收体系完备且自我定性诚实。**评审意见：通过（带修订项）**——建议完成 P1-1～P1-7 的计划小修订后冻结 API 进入 R0；P2 项在 R0 合同一并收口即可。本评审未运行任何测试或基准，全部 NOT_RUN 状态维持不变。
