# 迭代52-动态Data生命周期管理 计划评审

评审人：senseNova（商汤日日新）  
评审日期：2026-12-09  
评审对象：`docs/_internal/opts/requirements/迭代52-动态Data生命周期管理/迭代计划.md`（v1.2）  
评审范围：仅迭代计划正文 + 当前 `dev` 工作区源码，未参考其他评审文档

---

## 一、总体评价

这是一份**成熟度很高、可直接进入 R0 的计划**。计划最突出的优点是：

1. **基线事实经核查准确**。计划第2节对源码现状的关键判断均可在当前 HEAD（`301da2d53`）上复现：`Cerebro` 恰好 19 个 `ParameterDescriptor`、`_runnext` 含 `data0_direct_load` 短路、`Strategy._start` 含 `_fast_simple_next` 短路、`BackBroker._execute` 对 `getpremiumvalue` 的空头开仓硬拦截、`Strategy._fee_correction_trades / _fee_corrections_applied` 存在、`BackBroker` 维护 `long_positions / short_positions / d_credit / _ocos / _pchildren`、`LineBuffer` 拥有 `bindings / addbinding / minbuffer / qbuffer / exactbars`。这说明 v1.2 的"可执行性审查"不是纸面推演。

2. **v1.2 对 iter28 门禁的规避方案正确**。计划没有在 `Cerebro` 上新增 `data_mode` / `history_policy` 类级描述符（那会把描述符数从 19 推到 21 并破坏 `test_cerebro_iter28_compatibility.py`），而是采用与 `add_live_bar_cohort` 一致的显式配置方法 `configure_history_policy(...)` + `add_dynamic_universe(...)`。这是本计划最关键的设计取舍，方向正确。

3. **订单历史归档的内存合同写得极细**。第6.4节对 `Order` / `OrderExecutionBit` / `Trade` 三类记录的独立推进时点、`_BoundedExBitRing` 滑窗（绝对序号 `base_offset` + `p1/p2`）、`_fee_correction_trades` 映射清理、双层封存壳协议、SQLite WAL 事务参数（`cache_size=-65536` ≤64 MiB）、查询快照水位 `snapshot_seq`，均已达到可直接拆解为单测的粒度。

4. **规模门槛是数值化的、可反证的**。B1 稳态比值 ≤1.20/1.25、B2/B3/B4–B6 峰值 RSS ≤2 GiB、封存壳存量归零、文件描述符预算、SQLite 页缓存 ≤64 MiB、写入批次 1,024 条或 4 MiB——这些不是"快了就行"，而是可 PASS/FAIL 的硬指标，符合计划自己声明的"不能只用策略少循环了作为引擎优化验收"。

5. **诚实标注不支持组合**。`runonce=True`、`preload=True`、`oldsync=True`、多 Strategy 共享、`account_book`、`_use_event_feed_run`、`live_bar_cohort`、replay/resample、cheat-on-open/close、宽表 Analyzer 等均在启动行情源前显式拒绝，不静默回退。

主要风险不在"计划写得对不对"，而在**实施复杂度**：R2 和 R3 分别同时触动引擎核心调度（`cerebro.py`、`_cerebro/execution.py`、`_cerebro/runnext.py`、`strategy.py`、`lineiterator.py`）和撮合/订单/历史核心（`brokers/bbroker.py`、`order.py`、`trade.py`、`strategy.py`），加上新增 `backtrader/data_lifecycle/` 与 `backtrader/history_archive/` 两个子包。**全策略回归（`make test-strategies`）一旦在这两轮失败，定位成本会很高**。下文第三节列出建议的降险措施。

---

## 二、源码事实核查（评审者独立复现）

| 计划声明 | 核查方法 | 结果 |
|---|---|---|
| `Cerebro` 有 19 个 `ParameterDescriptor` | 运行 `python -c "from backtrader import Cerebro; ..."` | ✅ 19 个，名称与 iter28 门禁冻结清单一致 |
| `_runnext` 含单源短路 `data0_direct_load` | `inspect.getsource(runnext)` 关键词检索 | ✅ 命中 |
| `Strategy._start` 含 `_fast_simple_next` 短路 | `inspect.getsource(Strategy._start)` | ✅ 命中 |
| `BackBroker._execute` 对 `getpremiumvalue` 空头开仓硬拦截 | `inspect.getsource(BackBroker._execute)` | ✅ 命中 "option seller margin reservation unavailable" |
| `Strategy` 持有 `_fee_correction_trades` / `_fee_corrections_applied` | `inspect.getsource(Strategy)` | ✅ 命中 |
| `BackBroker` 维护 `long_positions / short_positions / d_credit` | `inspect.getsource(BackBroker)` | ✅ 命中 |
| `BackBroker` 维护 `_ocos` / `_pchildren` | 同上 | ✅ 命中 |
| `LineBuffer` 拥有 `bindings / addbinding / minbuffer / qbuffer / exactbars` | `inspect.getsource(LineBuffer)` | ✅ 命中 |
| 计划 v1.2 复核基线 `8cc8f14c7` 已合入迭代 53–79 | `git log --oneline 8cc8f14c7 -1` | ✅ 该提交在当前 `dev` 历史中，且当前 HEAD `301da2d53` 比其多 1 个提交（`perf(trade-logger)`） |

**结论**：计划第2节"当前代码基线与缺口"表的每一行都可在源码中找到对应证据。计划没有引用已经不存在的接口，也没有虚构当前不存在的引用链。这在大型迭代计划中并不常见，值得肯定。

唯一需要R0 时注意的细节：当前 HEAD 已经领先计划写作时的 `8cc8f14c7` 一个提交（`301da2d53`，TradeLogger 改动）。R0 立项时应重新记录当时 HEAD，并在静态基线中确认 TradeLogger 改动是否影响第 2 节 Observer/TradeLogger 相关判断。

---

## 三、关键设计决策点评

### 3.1 iter28 门禁规避：设计正确，建议 R0 补一项反向测试

**决策**：不新增类级 `ParameterDescriptor`，改用显式方法 `configure_history_policy(history_policy)` 与 `add_dynamic_universe(catalog, feed_factory, retirement_policy)`。

**点评**：这是本计划最重要、也最容易被忽略的约束。如果直接加 `data_mode` / `history_policy` 类级参数，`vars(Cerebro)` 的描述符数从 19 → 21，`test_cerebro_iter28_compatibility.py` 立即失败，同时 `from backtrader.cerebro import *` 星号导出会被污染。计划主动识别并绕开这一点，方向正确。

**建议**：R0 冻结合同时，除 AC52-01 的"不破坏"测试外，补一项反向测试：**故意在某个 fixture 分支上新增一个类级 `ParameterDescriptor`，验证 iter28 门禁测试确实会失败**。这是确保门禁长期有效的"金丝雀"，否则门禁本身可能因后续重构而悄悄失效。

### 3.2 单源短路禁用：识别到位，方案需要 R0 细化

**决策**：启用动态模式或 `history_policy` 时显式关闭 `_runnext.data0_direct_load` 与 `Strategy._start._fast_simple_next` 短路。

**点评**：单固定标的 Feed + 动态宇宙是计划的标准用法，如果不禁用短路，引擎会在首根 bar 之前提前 `return`，动态调度和归档收尾都会被绕过——这个坑很难在生产测试中发现。计划把这条显式写出来，说明作者对现有代码短路路径有真实理解。

**建议**：R0 时明确"禁用方式"。当前计划只说"显式禁用"，未规定是：
- (a) 在 `Cerebro` 实例上设置标志位，`_runnext` / `_start` 读取后走全路径；还是
- (b) 在 `runnext.py` / `strategy.py` 的短路 `if` 条件里追加动态模式判断。

方案 (b) 改动面更小但每次判断有 `getattr` 开销；方案 (a) 更干净但需要在 `Cerebro` 上持有状态。建议 R0 拍板并在 AC52-01 中固化。

### 3.3 双层封存壳协议：设计精巧，第一层实现需谨慎

**决策**：合约进入 `ARCHIVED` 时（第一层）保留轻量壳对象、关闭文件、`lines` 换成 `_ArchivedLinesSentinel`、断开 `_env/_feed/_store/_filters/notifs`；当所有关联 `Order` 和闭合 `Trade` 也归档后（第二层）框架不再持有壳的强引用，由 Python 引用计数自然回收。

**点评**：这个设计同时解决了三个问题：
- 已退市合约不占用重型 Feed 内存；
- 用户外部保留 `Order` 时 `order.data` 身份稳定、访问行情明确报错（而不是返回 0.0 或旧价格）；
- 框架自身不残留十万个空壳 `Data` 对象。

**建议**：第一层实现需要特别小心 `Data` 对象的引用图。`backtrader.feed.DataBase` 及其子类通过 `_env / _feed / _store / _filters / notifs / _owner` 等属性反向持有 `Cerebro`；`_ArchivedLinesSentinel` 替换 `self.lines` 后，必须同步审计 `DataBase` 上所有可能间接拽住 `Cerebro` 的属性（例如 `_clock`、`_owner`、`_compression` 内部引用等）。建议在 R3 验收时用 `gc.get_referrers(archived_data_shell)` 逐个列出壳的引用者并写进验收记录，而不仅依赖 RSS 下降。

### 3.4 `_BoundedExBitRing`：正确解决了 `p1/p2` 错位

**决策**：引入 `base_offset` 绝对序号，`p1 / p2` 定义为单调递增的绝对片段序号，`iterpending()` 按 `[p1 - base_offset, p2 - base_offset)` 安全切片。

**点评**：原有 `exbits: deque` 在 `clone()` 通知副本上共享 `p1/p2`，一旦从左侧裁剪就会导致 `p1/p2` 错位并重复或漏投递执行片段。`base_offset` 方案本质上把 `p1/p2` 从"相对索引"升格为"绝对序号"，裁剪只动 `base_offset`，不动 `p1/p2`。这是正确的工程选择。

**建议**：单测需覆盖一个反例：**通知副本的 `p1 < base_offset` 时 `iterpending()` 必须抛内部不变式异常**，不能静默裁剪。计划 §6.4.3 已明确"绝不裁剪越过该水位，违反时立即抛出内部不变式异常"，请在 R3 实施时把这条反例写成独立的 `test_exbit_ring_invariant.py`。

### 3.5 `effective_at` vs `known_at` 分离：反未来信息的关键

**决策**：区分"条款生效时间"和"策略已知时间"；策略不能查询当时未知的上市、退市或条款变化；目录离线建立不授予未来信息使用权。

**点评**：这是避免回测未来函数的关键设计，在期权链动态宇宙场景下尤其重要（历史时点的期权挂牌信息可能是离线全量构造的）。计划把它明确写出来，并配套 AC52-03 的反例测试，值得肯定。

**建议**：R1 实施时建议给 `InstrumentCatalog` 提供两个查询接口：`get_instrument_at(instrument_id, known_at)` 与 `get_instrument_latest(instrument_id)`，前者用于回测调度，后者仅用于离线分析。两个接口的命名区分可以让"未来信息不能进入策略路径"成为类型层面的事实，而不是文档约定。

### 3.6 `BacktestOptionCommInfo` 与 `OptionPremiumCommInfo` 边界

**决策**：不放宽 `OptionPremiumCommInfo` 的 `getpremiumvalue` 空头开仓硬拦截；本轮单独提供 `BacktestOptionCommInfo` 用于现金结算回测，通过显式参数（而非 `getpremiumvalue` 钩子）固定乘数、权利金、保证金和手续费。

**点评**：`BackBroker._execute` 对 `getpremiumvalue` 的拦截是 SDK 实盘证据边界的一部分，放宽它会破坏既有安全回归。本轮用**平行的 `BacktestOptionCommInfo` + 独立现金结算处理器**来覆盖回测多空需求，而不是修改现有类，这是正确的隔离方式。

**建议**：R3 实施 `BacktestOptionCommInfo` 时，**不要让它继承 `OptionPremiumCommInfo`**（那会连带继承 `getpremiumvalue` 并被 `_execute` 拦截）。建议直接继承基础 `CommInfoBase`，并写一个静态断言单测 `assert not hasattr(BacktestOptionCommInfo, 'getpremiumvalue')`，防止后续维护误加。

---

## 四、需要关注的实施风险

以下风险不是计划的错误，而是计划本身已经识别、但需要在 R0/R1 时提前降险的事项。

### 4.1 R2/R3 改动面过宽，全策略回归可能成为主要瓶颈

R2 同时触动 `cerebro.py`、`_cerebro/execution.py`、`_cerebro/runnext.py`、`strategy.py`、`lineiterator.py`；R3 同时触动 `brokers/bbroker.py`、`order.py`、`trade.py`、`strategy.py`、`analyzer.py`。计划要求两轮均通过 `make test-strategies` 全策略回归。

**建议**：R2 和 R3 各自内部分小步提交：
- R2 至少拆为 (a) 受管调度集合与固定时钟接入（不动指标），(b) `DynamicIndicatorScope` 与预热回放，(c) 共享固定标的 bindings 隔离。每小步独立跑 `make test-strategies`。
- R3 至少拆为 (a) `BackBroker` 活跃非零持仓索引 + 零仓键清理，(b) `_BoundedExBitRing` + 滑窗裁剪，(c) `_fee_correction_trades` / OCO `_ocos` / bracket 清理，(d) SQLite WAL 归档与 `HistoryReader`。每小步独立跑 `tests/unit/test_broker*` 与相关订单测试，最后再跑全策略。

### 4.2 B2 数据集生成与存储成本

B2 要求 100,000 合约 × 25 根日 bar = 2,500,000 根 bar，离线生成到磁盘分片文件。按每月/批次分片设计可避免 macOS 十万碎文件 inode 抖动，但生成过程本身和磁盘占用需提前规划。

**建议**：R1 与 B0 smoke 并行启动合成数据生成器，把生成耗时和磁盘占用单独报告，不要等到 R5 才发现生成器跑不动。计划 §9.1 已经要求"单独报告生成/建目录耗时与磁盘量"，请在 R0 就把这一项从 R5 提到 R1。

### 4.3 封存壳与 `weakref` 探针的内存预算

计划 §9.3 要求 `weakref` 探针总数 ≤256，覆盖 `OrderParams`、`created/executed`、`_BoundedExBitRing`、`TradeHistory`、`owner/data/parent/Trade` 引用。

**建议**：`weakref` 探针本身有内存开销且会影响 GC 行为。建议在 B4/B5/B6 中把探针的内存统计单列，不与 `Order` / `Trade` 主对象预算混算。计划 §9.3 已声明"不能因共享引用重复计算同一 Feed"，同样的原则建议显式扩展到探针本身。

### 4.4 `history_policy` 与静态回测的耦合

计划 §3.1 允许"固定 Feed 的普通历史逐 bar 回测也可单独启用" `history_policy`，这实际上让 SQLite 归档路径进入静态回测的常规路径。这对高频单品种下单场景（计划 §1 第 7 项需求）是必要的，但也意味着**静态模式的部分测试矩阵也要覆盖归档开启状态**。

**建议**：R0 时明确列出"静态 + 归档"模式的测试范围，至少覆盖：`tests/unit/core/test_strategy_*` 中订单通知相关的几个关键测试在 `history_policy` 开启后仍然 PASS。不需要全策略，但需要明确选择哪些作为回归门禁。

### 4.5 `DynamicIndicatorScope` 与迭代 79 的边界

计划 §6.1 要求 `DynamicIndicatorScope` "对齐迭代 79 的周期边界，不触碰 `Strategy._user_minperiod` 或 `Strategy._minperiods`"。这是防止动态合约预热污染全局 minperiod 的关键约束。

**建议**：R2 实施时，建议在 `DynamicIndicatorScope` 的 `addindicator` 路径上加一个运行时断言：`assert getattr(self, '_is_dynamic_scope', False)` 且禁止写入 `Strategy._user_minperiod`。迭代 79 的 `a84fa3792` 提交刚分离了 `_user_minperiod`，这条断言可以防止回归。

---

## 五、文档与计划本身的改进建议

以下均为编辑性建议，不影响技术方向：

1. **版本演进说明可压缩**。v1.1 与 v1.2 的变更条目可以合并为"v1.1 → v1.2 变更摘要"，把 5 项加固压缩为一段，把具体细节留给第 6/9 节正文。当前 v1.2 说明与正文有较多重复（例如 `_BoundedExBitRing`、`last_trade_at` 收尾语义在两处各写一遍）。

2. **建议补一节"术语表"**。本计划术语密集：`封存壳`、`受管调度集合`、`双层释放协议`、`绝对序号滑窗`、`快照水位`、`durability: LIVE / PENDING_FLUSH / DURABLE`。新人第一次阅读时容易混淆"受管调度集合"与"活动集合"。建议在第 1 节后补 0.5 页术语表。

3. **第 8 节 AC 矩阵建议加"所属轮次"列**。当前 AC52-01–34 与 R0–R5 的对应关系需要读者自己从第 7 节退出条件中反查。建议在 AC 表格里直接加一列"R#"，方便后续逐轮登记状态。

4. **Git 基线建议在 R0 时刷新**。当前计划基线 `8cc8f14c7`，但 HEAD 已是 `301da2d53`（领先 1 个提交）。R0 立项时应重新记录 HEAD 并确认 TradeLogger 改动不影响 Observer 相关判断（§2 最后一行）。

5. **第 3.2 节"不支持组合"清单建议表格化**。目前是一段文字列出了 15+ 项不支持组合。改成"能力 / 是否支持 / 拒绝方式 / 拒绝时机"四列表格，更便于 R0 时逐项对应能力检查代码。

---

## 六、结论

**建议通过 R0 立项**，按本计划进入实施。计划对源码基线的把握准确、对 iter28 门禁的规避方案正确、对订单历史归档的内存合同写得足够细、对规模门槛的数值化设计合理，整体成熟度高于一般迭代计划。

主要后续工作不是修改计划方向，而是在 R0/R1 时落实本文第三节列出的 6 项设计细化（iter28 反向金丝雀测试、短路禁用方式拍板、封存壳引用审计方法、`_BoundedExBitRing` 反例单测、`get_instrument_at` vs `get_instrument_latest` 接口分离、`BacktestOptionCommInfo` 不继承 `OptionPremiumCommInfo`），以及第四节列出的 5 项降险措施（R2/R3 内部分小步提交、B2 生成器提前到 R1、`weakref` 探针内存单列、静态+归档模式回归选择、`DynamicIndicatorScope` 运行时断言）。

全部 AC52-01–34 与 B0–B6 当前均为 `NOT_RUN`，本评审只对计划本身的可执行性与设计取舍做判断，不构成对未实施功能的验收。
