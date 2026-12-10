# 迭代52 动态 Data 生命周期管理 — 评审文档（deepseek）

- **评审对象**：`docs/_internal/opts/requirements/迭代52-动态Data生命周期管理/迭代计划.md`，v1.2，2026-12-09。
- **评审范围**：仅该迭代计划与其对应源码；未阅读同级其他评审文档（包括 `评审文档-senseNova.md`），也未把其他迭代计划或验收文档作为评审依据。
- **代码基线**：当前工作树 `dev` HEAD `301da2d53`。计划声明复核基线为 `8cc8f14c7`；两者差异仅涉及 `observers/trade_logger.py`、对应测试及示例 runner，对本文核对的引擎、Broker、Order、Feed、Strategy 结构无影响。工作树中计划文件本身有未提交修改。
- **评审方法**：逐条核对计划第 2 节“当前代码基线与缺口”的源码断言；运行计划依赖的公开门禁测试；用最小探针验证 `DynamicIndicatorScope` owner 协议与 `exactbars=1` 单源快路径边界；复核 B0–B6 的算术与资源门槛。
- **总体结论**：**方向正确，但不能按当前 v1.2 直接进入 R0/R2 实现。建议修订为 v1.3 后再启动 R0；至少先闭合本文 P0 的五项合同缺口。**

---

## 0. 结论摘要

1. **基线判断总体准确**。计划对以下事实的判断与源码一致：`Cerebro` 类级 19 个 `ParameterDescriptor` 与 `cerebro_star` 门禁、`_prepare_run` 对所有 `self.datas` 执行 start/reset/可选 preload、`fromdate/todate` 在读记录之后过滤、`_runnext`/`_runonce` 建立局部 datas 列表、单固定标的存在 `data0_direct_load` / `_fast_simple_next` 快路径、`OrderData.exbits` 是浅拷贝共享的 `deque`、`Strategy._fee_correction_trades` / `_fee_corrections_applied`、`TradeHistory.doupdate` 持有 `Order`、Broker 的 `orders/submitted/pending/positions/long_positions/short_positions/d_credit/comminfo`、`OptionPremiumCommInfo` 的空头拦截、`stdstats` 默认 Observer、`getdatabyname` 走 `datasbyname`、`TradingCalendarBase` / `ExchangeSessionCalendar`、`CsvSink` 全量收集，以及 cohort/EventFeed 专用运行路径。这一点说明计划不是“拍脑袋设计”，而是对当前代码做过实质核查。

2. **架构方向合理**。把动态 Data 放进独立受管注册表、不污染 `Cerebro.datas/feeds/datasbyname`；用 `WARMING/ACTIVE/DRAINING/ARCHIVED` 状态机和同刻六阶段顺序；用独立 `DynamicIndicatorScope` 隔离指标子图；用双层封存壳解决“历史订单仍引用旧 Data”与“框架不再持有十万壳”的矛盾；用 SQLite 不可变记录解决订单历史有界归档。这些方向都与 Backtrader 现有“Strategy 拥有固定 datas + Indicator owner 树 + Broker 以 Data 为持仓键”的结构相容。

3. **当前版本仍不是可执行合同**。至少有五处若按字面实施会得到错误实现或错误验收：
   - `DynamicIndicatorScope` 只实现“最小 owner 协议”不会被当前 `OwnerContext`/`findowner` 识别；
   - 对共享固定标的调用 `minbuffer()` 会在扩容时 `reset()`，不是“单调不减就安全”；
   - `_BoundedExBitRing` 的绝对序号、空区间、原单与通知副本、外部持有副本的语义没有闭合；
   - 封存壳只断开通用字段，没有覆盖 PandasData/CSV/分片 Feed 的专属源缓存；
   - 预热回放只写了“作用域内回放”，没有定义历史 bar 是进入真实 Data lines 还是独立克隆，以及 QBuffer/固定标的历史取值路径。

4. **建议结论**：**有条件通过（需修订后进入 R0）**。R0 可以作为“合同与基线轮”启动，但 R0 的退出条件必须包含上述五项的可执行反例/探针，而不是只写文档；R2/R3 在 v1.3 合同闭合前不建议开始。

---

## 1. 计划与源码事实核对

下表只列计划明确引用、且会直接影响实现的事实。行号为当前工作树（与计划复核基线在这些文件上一致）。

| 计划断言 | 源码证据 | 核对结论 |
|---|---|---|
| `Cerebro` 类级恰好 19 个 `ParameterDescriptor`，公开签名与 `cerebro_star` 被门禁锁定 | `backtrader/cerebro.py:425-461`；`tests/unit/core/test_cerebro_iter28_compatibility.py:110`、`:126` | 属实。本次运行该门禁通过；新增描述符或公开模块级导入会破坏门禁 |
| `_prepare_run` 遍历所有已注册 Data，reset/start，并可能 preload | `backtrader/_cerebro/execution.py:361-390` | 属实。动态 Feed 不在 `self.feeds/self.datas` 时不会在启动阶段被打开 |
| `fromdate/todate` 在读记录后过滤；CSV `start` 打开文件 | `backtrader/feed.py:923-1057`、`:1343-1366` | 属实。时间过滤不能替代激活管理 |
| `_runnext` / `_runonce` 各自建立局部数据列表并逐轮/逐批遍历 | `backtrader/_cerebro/runnext.py:460-470`、`backtrader/_cerebro/runonce.py:62-79` | 属实 |
| 单固定 Data 且无固定指标时存在 `data0_direct_load` / `_next_fast_simple_direct_clock` / `_fast_simple_next` 快路径 | `backtrader/_cerebro/runnext.py:659-770`、`:1191-1207`；`backtrader/strategy.py:1935-2040` | 存在。但计划引用的“runnext 424–526 行”“strategy 1357–1381 行”不正确；当前实际位置约为 659–770 行与 1935/2018–2040 行 |
| `OrderData.exbits` 是 `deque`，`p1/p2` 是切片下标，`clone()` 共享 exbits | `backtrader/order.py:259`、`:300-304`、`:388-403`、`:726-736` | 属实。通知副本是浅拷贝，`exbits` 为同一对象 |
| `Strategy._fee_correction_trades` 与 `_fee_corrections_applied` 按 `order.ref` 留存 | `backtrader/strategy.py:3249-3285` | 属实 |
| `TradeHistory.doupdate` 把 `order` 放进 `event.order` | `backtrader/trade.py:106-115`、`:460-476` | 属实 |
| Broker 的 `orders` 只 append，`pending/submitted/notifs` 为 deque，持仓按 Data 键保存 | `backtrader/brokers/bbroker.py:374-381`、`:400-401`、`:434-456`、`:1084-1090`、`:2519-2560` | 属实。`_get_value()` 遍历 `positions`；零仓键不清理会线性退化 |
| `BackBroker._execute` 对带 `getpremiumvalue` 的 `CommInfo` 拒绝 `opened < 0` | `backtrader/brokers/bbroker.py:1763-1782`、`:1988-2002`；`backtrader/commissions/option_premium.py:467` | 属实。计划引用的“697–705、839–847 行”不正确；当前实际位置为 1763/1988 附近 |
| `stdstats=True` 默认挂载 `Broker/BuySell/Trades/DataTrades` | `backtrader/_cerebro/execution.py:508-520` | 属实 |
| `TradeLogger` 默认仍可能是无界文件型 | `backtrader/observers/trade_logger.py:330`（`max_file_bytes` 默认 0）、`:1582-1599`（存在 opt-in `RotatingFileHandler`） | 结构属实，但当前 HEAD 已新增可选的 `max_file_bytes` 旋转；计划“未设置旋转/有界上限”的表述应改为“默认无界、可选旋转” |
| `getdatabyname` 通过 `datasbyname` 查找 | `backtrader/strategy.py:3857`、`backtrader/cerebro.py:510` | 属实 |
| 已有 `TradingCalendarBase` 与 `ExchangeSessionCalendar` | `backtrader/tradingcal.py:54`、`backtrader/futures/calendar.py:309` | 属实 |
| `CsvSink` 当前仍全量收集 | `backtrader/research/sink.py:11-15`、`:242` | 属实；文档明确写“不是低内存流式承诺” |
| `_live_bar_cohort` 与 `_use_event_feed_run` 各有专用路径 | `backtrader/cerebro.py:497-501`、`:813-814`、`backtrader/_cerebro/eventrun.py` | 属实 |
| 动态 Feed 绕过 `Cerebro.adddata()` | `backtrader/_cerebro/registry.py:419-435`、`backtrader/feed.py:326`、`:485` | 计划提到了“独立注册表”，但未说明必须补齐 `setenvironment()`、`_id`、feed 注册等 `adddata` 副作用（见 F11） |

**关于“200 单留存”诊断**：计划的结构判断是正确的（Broker 保留原单、Strategy 保留通知副本、`_fee_correction_trades` 保留 `order.ref -> Trade`、Pandas DataFrame 仍存活）。我用 202 根 bar 的合成 PandasData、200 笔交替市价单复现时得到 `Broker.orders=200`、`Strategy._orders=597`、`_fee_correction_trades=199`，而不是计划写的 `600/200`；差异来自最后一笔订单在尾部 bar 尚未完成。计划已说“R0 须将其变成可复现的基线用例”，这个方向正确；但 v1.3 应冻结具体 fixture、订单完成条件和精确预期计数，否则 R0 的“200 单基线”会随策略尾部行为漂移。

---

## 2. 高优先级问题（P0，R0 前必须修订）

### F1. `DynamicIndicatorScope` 的“最小 LineIterator owner 协议”当前不会被框架识别

**计划原文**：第 6.1 节要求 scope 实现“最小 `LineIterator` owner 协议：`addindicator`、`_lineiterators`、`_clock = dynamic_data`、`datas = [dynamic_data]`”，并在 `OwnerContext.set_owner(scope)` 中调用 `strategy.build_dynamic_indicators(data)`，收集整棵普通 Indicator/LineActions 子图。

**源码事实**：

- `OwnerContext.get_current_owner(cls_filter)` 只按 `isinstance(owner, cls_filter)` 过滤（`backtrader/metabase.py:81-99`）。
- `findowner()` 只查询 `OwnerContext.get_current_owner(cls)`，不再做栈帧推断（`backtrader/metabase.py:370-404`）。
- `LineIterator.__new__` / `dopostinit` 通过 `findowner(instance, LineIterator)` 找 owner，并在 `dopostinit` 里再次检查 `context_owner is not None and hasattr(context_owner, "addindicator")`（`backtrader/lineiterator.py:903-910`）；但前提仍是 `context_owner` 必须是 `LineIterator` 实例。
- `LineIterator._stage2()` 是 `LineIterator` 的方法，递归遍历 `self._lineiterators` 和 `self.datas`（`backtrader/lineiterator.py:1571-1630`）。
- `LineActions` 不是 `LineIterator`，它是 `LineBuffer` 子类，`_ltype = IndType`（`backtrader/linebuffer.py:1591-1597`）；Strategy 对“直接挂在策略上的 LineActions”使用独立的 `_stage2/_next_strategy_lineactions` 路径（`backtrader/strategy.py:800-844`），而不是把它们塞进 `_lineiterators[IndType]`。

**最小探针（本次实际运行）**：

```python
class FakeScope:
    def __init__(self, data):
        self.datas = [data]; self.data = data; self._clock = data
        self._lineiterators = {}
    def addindicator(self, ind):
        self._lineiterators.setdefault(ind._ltype, []).append(ind)

feed = bt.feeds.BacktraderCSVData(dataname='tests/datas/2006-day-001.txt')
scope = FakeScope(feed)
with OwnerContext.set_owner(scope):
    sma = bt.ind.SMA(feed.close, period=5)
```

输出：

```text
sma owner: MinimalOwner
sma._owner is scope: False
sma._clock: MinimalClock
```

这说明：一个“有 `addindicator`、`_lineiterators`、`_clock`、`datas` 的普通对象”不会被识别为 owner；SMA 落到 `MinimalOwner/MinimalClock`，不会被 scope 调度，时钟也不是 dynamic_data。计划把“最小协议”当作可执行方案，是不成立的。

**为什么这是 P0**：动态指标是 R2 的核心。如果 scope 不能成为真实 owner，`build_dynamic_indicators` 返回的顶层指标不会注册、不会推进；嵌套指标可能挂到父指标，但顶层图没有 owner。后续“作用域局部 `_stage2()`”“只推进一次”“归档时完整摘除”都无从谈起。

**修订建议（至少选一条并在 R0 固化）**：

1. **推荐**：让 `DynamicIndicatorScope` 成为真正的 `LineIterator` 子类（可无自有 lines，或使用专用 lines），在 `OwnerContext.set_owner(scope)` 中构建图；这样 `findowner(instance, LineIterator)` 和 `dopostinit` 都能识别。需要明确它的 `_ltype`、`_clock`、`datas`、`_minperiod`、`_stage2` 行为。
2. 或者：不依赖自动 owner 发现，构建后显式对每个顶层 indicator 设置 `_owner=scope`、`_clock=dynamic_data`，并调用 `scope.addindicator(ind)`；同时为嵌套子图提供递归注册。此方案必须证明不会破坏子指标的父 owner 关系。
3. `LineActions` 必须有独立清单和独立推进路径，不能简单塞进 `scope._lineiterators[IndType]`；否则会与父指标的 operand 推进重复。建议复用 `Strategy._stage2/_next_strategy_lineactions` 的“顶层 LineActions 单独推进、子 LineActions 由父指标推进”模式。

**R0 反例/验证**：用真实 `SMA/EMA/递归指标/嵌套指标` 各建一个 scope，断言 `sma._owner is scope`、`sma._clock is dynamic_data`、`len(scope._lineiterators[IndType])` 正确、每个节点每 bar 只推进一次；再加一个顶层 `LineActions`（如 `data.close - data.open`）验证只推进一次。

---

### F2. 对共享固定标的调用 `minbuffer()` 会重置固定 line，`minbuffer` 不是“单调不减就安全”

**计划原文**：第 6.1 节说“动态指标在 `qbuffer` 阶段若对输入源调用 `minbuffer(size)`，对共享固定标的只能单调不减（或要求固定标的预先声明足够窗口上限），归档单个动态合约时严禁清空、重置或缩小共享固定标的及其指标的缓存”。

**源码事实**：

- `LineBuffer.minbuffer(size)` 只有在 `mode == QBuffer` 且 `maxlen < size` 时才动作；一旦动作，会设置 `maxlen = size`，然后 **调用 `self.reset()`**（`backtrader/linebuffer.py:586-605`）。
- `LineBuffer.reset()` 在非 preserve 分支会新建 `array.array("d")` 或新的 `deque`，并清空 `lencount/idx/extension`（`backtrader/linebuffer.py:490-556`）。
- `LineIterator.qbuffer()` 会递归 `self._lineiterators[IndType]` 的 `qbuffer`，并对 `self.datas` 逐个调用 `data.minbuffer(self._minperiod)`（`backtrader/lineiterator.py:2196-2204`）。
- 因此，即使 `size` 只是“变大”，`minbuffer` 也会 `reset()` 共享固定 line。计划写的“只能单调不减”并不能避免重置；“要求固定标的预先声明足够窗口上限”才是唯一安全路径，但计划把它写成括号里的可选项。

**为什么这是 P0**：动态指标如果引用 `underlying.close` 或固定标的指标，`scope.qbuffer()` 递归到该指标时会对固定标的 line 调用 `minbuffer`。若动态指标的窗口大于固定标的当前 QBuffer `maxlen`，固定标的会被 `reset()`：历史值、`lencount`、`idx` 全丢，后续固定标的指标、策略时钟、已有动态合约全部错位。这是“运行时静默破坏”，比直接报错更危险。

**修订建议**：

1. 在激活任何动态 scope 之前，计算该 scope 及其所有子图对固定标的 line 的最大窗口需求；要求固定标的对应 QBuffer `maxlen >= 该需求`。不满足时 **在打开行情源前失败**，而不是在 `qbuffer()` 里扩容。
2. 禁止对共享固定标的调用 `minbuffer()`。在 `DynamicIndicatorScope.qbuffer()` 中拦截对非本 scope 所有的 line 的 `minbuffer`；或使用只读 `LinesCoupler` + 独立窗口副本，避免触碰固定 line。
3. 若必须扩容固定标的，只能在 run 启动前的准备阶段一次性完成，不能在动态合约激活/归档阶段做；并且必须有 `lencount/array/values` 不变性测试。
4. 把 AC52-10 的“不误释放或缩窗”拆成可执行断言：固定标的 `len/array/lencount/idx` 在动态激活前后完全一致；窗口不足时启动前失败。

**R0 反例**：固定标的 QBuffer 窗口 8，动态指标需要 20；当前实现会 `reset()` 固定标的。修订后应在 `add_dynamic_universe`/run preflight 报“fixed underlying window budget insufficient”，且不打开动态源。

---

### F3. `_BoundedExBitRing` 的绝对序号与裁剪合同没有闭合

**计划原文**：第 6.4.3 节提出 `OrderData.exbits` 使用带 `base_offset` 的 `_BoundedExBitRing`；`p1/p2` 改为绝对成交片段序号；`iterpending()` 按 `[p1 - base_offset, p2 - base_offset)` 切片；若存在未消费通知副本其 `p1 < base_offset`，不得裁剪；`order.executed` 累计标量与 `iterpending()` 语义 100% 不变。

**源码事实**：

- `OrderData.exbits` 是 `collections.deque`（`backtrader/order.py:259`）。
- `__len__` 返回 `len(self.exbits)`（`:300`），`__getitem__` 直接 `self.exbits[key]`（`:304`）。
- `iterpending()` 是 `itertools.islice(self.exbits, self.p1, self.p2)`（`:394`）。
- `markpending()` 是 `self.p1, self.p2 = self.p2, len(self.exbits)`（`:403`）。
- `clone()` 先 `self.markpending()`，再 `copy(self)`（`:406-412`）；`OrderBase.clone()` 再 `obj.executed = self.executed.clone()`（`:726-736`）。因此原单与通知副本是浅拷贝，共享同一个 `exbits`，各自持有 `p1/p2` 快照。

**缺口一：`p1/p2` 可能落到 `base_offset` 以下，`islice` 会报负索引**。以当前语义为例：

1. 初始 `p1=0,p2=0`，`exbits=[]`。
2. `addbit(A)` 后 `len=1`。
3. `clone()` → 原单 `markpending`：`p1=0,p2=1`；副本1 `p1=0,p2=1`。
4. `addbit(B)` 后 `len=2`。
5. `clone()` → 原单 `markpending`：`p1=1,p2=2`；副本2 `p1=1,p2=2`；副本1 仍 `0,1`。
6. 两个通知都被消费并确认后，安全水位为 2；ring 从左侧弹出 A、B，`base_offset=2`，deque 为空。
7. 原单此时仍是 `p1=1,p2=2`。若用户/代码调用原单的 `iterpending()`，按计划公式得到 `[1-2, 2-2) = [-1,0)`，`islice` 对负 start 会抛 `ValueError`。在旧语义下，原单 `iterpending()` 会返回 B（最近一次 clone 的区间）；新语义下 B 已被裁剪，应返回空，而不是抛负索引或错位。

这不是边界情况：原单是 `Broker.pending` 中的长寿命 Partial 单，用户可能持有并调用 `iterpending()`；`transactions.py` 等适配器也会按 pending 迭代。计划说“100% 不变”，但至少需要定义“`p2 <= base_offset` 时为空”“`p1 < base_offset < p2` 时是 invariant 还是部分视图”。

**缺口二：`base_offset` 到底放在哪里没有说清**。如果 `base_offset` 是 `OrderData` 的普通属性，`copy(self)` 会把当前值复制给每个副本；后续原单推进 base 时，副本的 base 会 stale。计划必须明确：`_BoundedExBitRing` 是 **一个共享对象**，由所有 `OrderData` 副本引用，`base_offset` 在共享对象内；`p1/p2` 才是每个副本自己的绝对计数器。否则副本的 `[p1-base, p2-base)` 会以错误的 base 计算。

**缺口三：如何知道“未消费的通知副本”**。计划只说“若存在尚未消费的通知副本其 p1 < base_offset，不裁剪”。但框架没有 clone 注册表；`OrderData.clone()` 直接返回副本。需要：
- 用有界 `weakref` 集合登记活跃副本（不能无限增长；用户长期持有时会 pin 住）；
- 明确“外部持有通知副本”会阻止窗口裁剪、导致内存不满足 B4/B5 上限；文档要像“外部保留原单”一样说明这一点；
- 明确原单本身是否算 pending 消费者（它不应阻止裁剪，但它的 p1/p2 需要被 normalize）。

**缺口四：`__len__`、`__getitem__`、`getpending`、`notification_copy` 的兼容语义**。`__len__` 当前返回 deque 长度；ring 下可能返回“窗口长度”或“历史总数”，两者都会改变现有行为。`backtrader/utils/trade_economics.py:92-107` 会 `copy(order.executed)` 并把 `exbits` 重建为 `type(order.executed.exbits)(bits)`；如果 `exbits` 变成 ring wrapper，这段代码会丢 base 或构造错误类型。`strategy.py:2958` 也直接读 `order.executed.exbits`。计划需要列出这些调用点的归档模式兼容策略。

**修订建议**：

1. 明确 ring 为单一共享对象；`p1/p2` 为每个 `OrderData` 副本的绝对序号；`base_offset` 只在 ring 内。
2. 定义 `normalize(p1,p2)`：`p2 <= base` → 空；`p1 < base < p2` → 若该副本是未消费通知副本则禁止裁剪，否则 clamp 到 `base`；`p1 >= base` → 正常切片。禁止负 `islice`。
3. 用 `weakref` 登记通知副本；只在所有活跃副本的 `p1 >= safe_seq` 时推进 base；外部持有副本 pin 住窗口，文档明确内存代价。
4. 明确 `__len__` 返回“当前窗口长度”还是“累计总数”，并在归档模式下保持旧 API 的可用语义；`__getitem__` 的负索引/越界必须抛明确的 `ArchivedHistoryAccessError`（或专用异常），不能返回截断值。
5. 更新 `trade_economics.notification_copy` 和 `plot_plotly` 等调用点；归档模式下它们要么走 ring-aware 复制，要么明确不支持。
6. 增加属性测试：任意 `addbit/clone/consume/trim/re-clone` 序列下，`iterpending()` 的结果与“旧 deque 语义下未被裁剪部分”逐条一致；原单在 `p2 <= base` 时返回空；未消费副本不会被越过。

**R0 反例**：上述 A/B 两步 clone 后裁剪到 2，再调用原单 `iterpending()`；当前公式会抛负索引。修订后必须返回空或明确异常，并在测试中固定。

---

### F4. 封存壳协议没有覆盖 Feed 专属源缓存，“不含任何 array/deque”不成立

**计划原文**：第 6.3 节说第一层封存“关闭底层文件/读取器，将 `lines` 替换为 `_ArchivedLinesSentinel`，断开 `_env/_feed/_store/_filters/notifs` 及动态指标作用域引用，使单个封存壳自身不含任何 `LineBuffer/deque/array` 且不反向拽住 `Cerebro`”。

**源码事实**：

- `PandasData.start()` 会把 `self.p.dataname`（DataFrame）转为 `self._df_values = df.to_numpy(copy=False)`，并生成 `self._dt_dtnum`（`backtrader/feeds/pandafeed.py:302-323`）；`_load()` 每 bar 从 `_df_values` 读取（`:369-385`）。仅替换 `lines` 不会释放 `p.dataname`、`_df_values`、`_dt_dtnum`。
- `CSVDataBase` 持有 `self.f` 文件句柄；`stop()` 会关闭并置 None（`backtrader/feed.py:1343-1366`），但 `_barstack/_barstash` 仍是 deque（`feed.py:170-171`），`notifs` 仍是 deque（`:179`），`_filters` 仍是 list（`:244`）。
- `DataBase._start_finish()` 在 `calendar is None` 时使用 `self._env._tradingcal`（`feed.py:326`）；封存后 `_env=None` 可以断开，但 `_calendar` 自身仍可能持有重对象。
- `DataBase.qbuffer()` 使用 `len(getattr(self._env, "datas", ()))` 决定 `extrasize`（`feed.py:485`）；封存后 `_env=None` 会改变行为（虽然归档后不应再 qbuffer）。

因此，计划声称的“单个封存壳自身不含任何 LineBuffer/deque/array”在当前 PandasData 实现下是 **不成立的**：`_df_values` 是 numpy ndarray，`p.dataname` 是 DataFrame，`_barstack/_barstash/notifs` 是 deque。即使 `lines` 换成哨兵，这些源缓存仍然把整份行情留在内存里。

**为什么这是 P0**：B2 要求“十万合约归档后封存壳存量回到 0，且 RSS 不随归档数线性增长”。如果每个封存壳仍持有 PandasData 的 `_df_values` 或 DataFrame，B2 的 RSS 目标不可能达到；更糟的是“框架持有十万封存壳”与“壳自身不含 array”之间的验收会被假通过（只看 `lines` 和 `_env`，不看 `_df_values`）。

**修订建议**：

1. 增加 **per-feed `seal()` 钩子**（`DataBase._seal_archived()` 或 `FeedBase` 协议），由各 feed 子类释放自己的源缓存：
   - CSV/单文件：关闭 `f`，清空 `_barstack/_barstash/_barstack_resume`、`notifs`、`_filters`；
   - PandasData：`p.dataname` 若为 DataFrame，替换为不可变源标识（路径/哈希/ID），清空 `_df_values/_dt_dtnum/_colmapping/_loaditems`；
   - 分片/字节偏移 reader：关闭游标/分片句柄，清空读取块缓存；
   - 通用：清空 `_calendar`、`_filters`、`notifs`、`_store`、`_feed`、`_env`。
2. 保留 `id(data)` 与不可变身份元数据（`instrument_id`、名称、资产类别、归档时间/原因），但不要用 `p` 中的原始 `dataname` 作为身份；身份元数据应放在独立 sidecar 或 Data 的 `__slots__` 字段。
3. 增加“封存壳属性探针”测试：对 CSV、PandasData、分片 reader 分别构造大源，归档后遍历 `__dict__`/`__slots__`，断言不存在 `ndarray`、`DataFrame`、`deque`、打开的文件对象；用 `weakref` 证明源 DataFrame/数组可被回收。
4. 明确 `p` 是否与 clone 共享；如果共享，不能原地清空 `p.dataname`，应使用独立 `_source_ref` 而非修改共享 params。

**附带问题**：`DataBase._start_finish` 用 `_env._tradingcal`，而动态 Feed 又绕过 `Cerebro.adddata()`；如果注册表不调用 `setenvironment(cerebro)`，动态 Feed 的 `_env` 为 None，日历/`qbuffer` extrasize 行为会与静态 Feed 不同。见 F11。

---

### F5. 预热回放的物理数据路径未定义

**计划原文**：第 6.1 节说“中途开始回测的历史回补采用有界读取和按时间顺序的作用域内预热回放：每根允许使用的历史 bar 推进一次完整子图，追平后才接入当前调度。回放不推进全局账户时钟，不调用交易决策或重放订单/结算；跨固定标的的依赖必须取得对应历史时点的值，无法取得时明确拒绝，不能代入当前值”。

**源码事实**：

- `DataBase.load()` 每次从 `_load()` 读一条并 forward 当前 lines；`datetime[0]` 随之前移（`backtrader/feed.py:923-1057`）。
- `Strategy._start()` 的指标推进依赖 `_clk_update()`/`len(data)`/`data.datetime[0]`（`backtrader/lineiterator.py:1947`、`strategy.py:1620-1680`）。
- 动态合约不在 `Strategy.datas` 中，因此其 `len/data.datetime` 不受 Strategy 全局 minperiod 约束；但 scope 的指标仍然绑定到该动态 Data 的 lines 和 `_clock`。

**缺口**：计划没有说明预热回放到底采用哪种物理路径：

- **路径 A**：在激活时把动态 Feed 的文件游标定位到 `activation_at - lookback`，顺序 `load()` N 根历史 bar 进入该动态 Data 的真实 lines，再读当前 bar；scope 指标在这些 lines 上逐 bar 推进。这样 `len(data)` 会从 N+1 开始，`data.datetime[-1]` 是历史，`datetime[0]` 是当前；QBuffer 窗口必须至少 N+1；固定标的历史值需要其 line buffer 保留对应历史。
- **路径 B**：用独立的 `WarmupDataView`/克隆 lines 回放，再把指标状态转移到真实动态图；这需要指标重新绑定或状态克隆，复杂度高。
- **路径 C**：为每个动态合约预计算指标值，再在真实图上“热启动”；这等于复制指标数学，违反计划“不要复制指标实现”。

计划只写“作用域内回放”，没有选路径，也没有定义：
- 回放 bar 是否进入 `data.lines`，是否影响 `len(data)`/`data.datetime[0]`/QBuffer；
- 回放期间 `data.next()` 与 `data.load()` 的调用边界；
- 固定标的历史值从哪里取（固定 line 的 QBuffer 是否保留到 `activation_at - lookback`）；
- 多合约同时激活时，回放顺序与固定时钟的关系；
- 回放失败/窗口不足时的失败点（必须在打开源前还是回放中）。

**为什么这是 P0**：R2 的“迟上市/短寿命/独立预热”全部依赖这条路径。若路径不定，R2 的实现会变成“边写边猜”，验收也无法判断“首个有效值与时间”是否正确。

**修订建议**：

1. 明确选择路径 A（推荐，最贴近现有 `load()`/QBuffer 语义）：动态 Feed 在激活时从源偏移读取 `[activation_at - lookback, activation_at)` 的有界历史，逐 bar 追加到真实 lines；scope 在每个 bar 上推进完整子图，不调用 Strategy；读完后再读当前 bar 并晋升 ACTIVE。
2. 明确 QBuffer 窗口：动态 Data 的 `maxlen` 至少 `lookback + 1`；固定标的的窗口必须覆盖动态 scope 所需的历史时点；不足时在打开源前失败。
3. 明确 `len(data)` 与 `datetime[0]`：回放结束后 `datetime[0]` 为当前 bar，`len(data)` 包含回放 bar；Strategy 的 `next` 只在 ACTIVE 后看到该 Data，不得在回放期间调用。
4. 明确固定标的历史值：只允许读取固定 line 中仍保留的值；若已被 QBuffer 裁剪，失败而不是代入当前值。
5. 增加测试：SMA/EMA/递归/嵌套指标在回放首根有效值的 `datetime` 和数值；短寿命合约 WARMING 直转 DRAINING；固定标的历史依赖不足时启动前失败。

---

## 3. 中优先级问题（P1，R0 合同冻结前应解决）

### F6. `comminfo` 以显示名称为键，动态合约复用代码时会串用或误删

**源码事实**：`BrokerBase.getcommissioninfo(data)` 通过 `_commission_lookup_keys` 依次尝试 `data.name`、`data._name`、`data._dataname`、`data.symbol`，然后查 `self.comminfo`（`backtrader/broker.py:172-200`、`:254-278`）。`addcommissioninfo(comminfo, name=None)` 也以 name 为键（`:330-338`）。

**风险**：动态 `instrument_id` 在运行内唯一，但“显示代码”可以按场所和生效区间重复（计划第 4.1 节明确允许）。如果动态 Data 的 `_name` 用显示代码，两个不同 `instrument_id`、同一显示代码的合约会命中同一个 `comminfo`；归档清理“按单合约专属 comminfo”时也可能把后续合约仍需要的条目删掉。计划第 6.2 节说“推荐同规则合约按资产类别/模板共享 CommInfo”，但没有规定查找键必须用 `instrument_id`，也没有规定 `d_credit`/`position` 的键规则。

**建议**：

1. 动态 Data 的 `_name` 或新增 `commission_key` 使用 `instrument_id` 派生的稳定唯一键；显示代码只用于日志/展示，不进入 `comminfo` 查找。
2. 若保留 name 查找兼容，新增 `instrument_id`/`asset_class` 级别的显式 `CommInfo` 注册和清理规则；归档时按唯一键删除，不按显示名删除。
3. 增加测试：两个合约共享显示代码、不同生效区间/不同手续费，分别下单/归档，断言 commission 计算正确、清理后无残留、后续合约仍能取到正确 `CommInfo`。

### F7. `stdstats=True` 的默认 Observer 与动态成员存在“静默漏记”

**源码事实**：`Cerebro` 默认 `stdstats=True`，会为每个 strategy 添加 `observers.Broker`、`observers.BuySell`（`barplot=True` 或 `multi`）以及 `observers.Trades` 或 `observers.DataTrades`（`backtrader/_cerebro/execution.py:508-520`）。这些 Observer 的 `datas` 来自 `strategy.datas`，而动态合约不在 `strategy.datas` 中（计划自己也明确这一点）。`Analyzer.__init__` 同样只绑定 `strategy.datas` 并生成 `data0/data1...` 别名（`backtrader/analyzer.py:135-152`）。

**风险**：计划说“任何依赖固定 `dataN` 映射的 Observer 须拒绝或要求显式配置有界参数”，但 `stdstats=True` 是**自动添加**的，用户可能没有显式要求 `BuySell/Trades`。如果能力检查只检查用户手动 `addobserver`，默认 Observer 仍会运行：它们只画/统计固定标的，动态合约的成交不会出现在 `BuySell/Trades` 图中，用户可能误以为统计完整。这违反计划自己写的“禁止静默漏记动态合约成交却伪装成完整统计”。

**建议**：

1. 动态模式默认要求 `stdstats=False`；若用户坚持 `stdstats=True`，在启动前显式移除/拒绝 `BuySell/Trades/DataTrades`，只保留账户级 `Broker`，并在文档中写明“动态合约不进入默认绘图 Observer”。
2. 或者把 `stdstats=True` 定义为“仅账户级”，自动跳过固定-data Observer；但必须显式记录跳过了哪些类，不能静默。
3. 把“默认 Observer 支持清单”纳入 R0 冻结，而不是只列用户自定义 Observer。

### F8. SQLite `temp_store=MEMORY` 与 WAL checkpoint 可能突破 2 GiB 上限

**计划原文**：6.4.2 节指定 `PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`temp_store=MEMORY`、`foreign_keys=ON`、`cache_size=-65536`；9.3 节要求进程 RSS ≤2 GiB。

**风险**：`cache_size=-65536` 只限制 page cache（64 MiB）；`temp_store=MEMORY` 会让 ORDER BY/GROUP BY/临时索引/大结果集排序使用内存临时 B-tree，这部分不受 page cache 限制。百万订单的分页查询如果带过滤/排序，可能临时物化大量行，RSS 可能远超 2 GiB。WAL 默认 `wal_autocheckpoint=1000` 页也可能在写入高峰触发 checkpoint 停顿；计划没有设置 `wal_autocheckpoint`、`journal_size_limit` 或 checkpoint 策略。

**建议**：

1. 默认 `temp_store=FILE`（或 `MEMORY` 仅在查询确实有界且经过测量时使用）；对分页查询要求走覆盖索引，避免临时 B-tree。
2. 明确 `wal_autocheckpoint`、`journal_size_limit`、`busy_timeout`；B4 记录 checkpoint 次数/停顿。
3. 在 B4 增加一个“带状态/时间过滤 + 排序”的分页查询，测峰值 RSS 和临时文件大小，而不是只测按主键顺序翻页。

### F9. `Order.Close` 在最终可交易 bar 的落点缺少具体机制

**源码事实**：`BackBroker._try_exec_close()` 通过 `order.dteos` 判断：`dt0 >= order.dteos` 时按 `pclose` 执行；否则只设置 `order.pannotated=pclose`，等待下一根 bar 以 `ago=-1` 执行（`backtrader/brokers/bbroker.py:2144-2167`、`:2397-2398`）。分钟 bar 的 `datetime[0]` 通常早于当日 `sessionend`，所以最后一根分钟 bar 上 `dt0 < dteos`，会走 annotate 分支；若后面没有 bar，就永远不会成交。

**风险**：计划第 5.2 节要求“最后一根可交易 bar 上的 `Order.Close` 按最终会话收盘直接完成撮合（等价于该合约最终 bar 强制 `eosbar` 终结语义）”，但没有说明由谁、在哪一步把该 bar 标记为最终可交易 bar，也没有说明 `dteos` 是否被覆盖、`pannotated` 是否还使用。若只写“等价于 eosbar”，实现者可能改全局 `eosbar` 或错误地让 `ago=-1` 读取不存在的下一根 bar。

**建议**：

1. 在受管生命周期控制器中为每个合约维护 `last_trade_bar_dt`/`final_close_price`；当阶段 3 判定当前 bar 是最终 bar时，显式调用 `_try_exec_close` 的“final bar”分支（`ago=0, execprice=pclose`），或临时把该 order 的 `dteos` 设为当前 bar 时间。
2. 明确 `Order.Close` 的买/卖方向、部分成交、剩余数量、无 position 时拒绝、最终 bar 无 close 值时失败。
3. 增加日线/分钟线、Close 单与普通 Limit/Stop 混合、最终 bar 前已部分成交的测试。

### F10. `Cerebro.run()` 的“空 datas 早退”会绕过动态模式 preflight

**源码事实**：`Cerebro.run()` 在参数处理和 `_resolve_run_flags` 之前就有 `if not self.datas: ... return []`（`backtrader/cerebro.py:868-872`）。动态模式要求“至少一个固定时钟来源”，计划第 5.2 节也明确“首个短命期权不能充当唯一时间来源”。如果用户只调用 `add_dynamic_universe()` 而没有 `adddata()` 固定标的，`run()` 会静默返回空列表，而不是报“缺少固定时钟”。

**建议**：

1. 将动态模式/`history_policy` 的 preflight 提到空 datas 早退之前；或在 `add_dynamic_universe()` 注册时要求已存在固定 Data，否则立即报错。
2. preflight 统一检查：固定时钟存在、`runonce/preload/oldsync` 关闭、`exactbars` 合法、`EventFeed/cohort/channel` 未启用、单 Strategy、无 `account_book`、`stdstats`/Observer 能力通过、`writer`/Timer 能力通过。
3. 增加反例：只有 dynamic universe、没有 fixed data，`run()` 必须失败而不是 `[]`。

### F11. 动态 Feed 绕过 `adddata()` 后，`setenvironment`/`_id`/feed 语义必须补齐

**源码事实**：`Cerebro.adddata()` 不只是 append：它设置 `data._name`、`data._id = next(self._dataid)`、`data.setenvironment(self)`、`self.datasbyname[data._name]`、`self.feeds.append(feed)`、`_maybe_add_store(data)`（`backtrader/_cerebro/registry.py:419-435`）。`DataBase._start_finish()` 在 `calendar is None` 时读 `self._env._tradingcal`（`feed.py:326`）；`DataBase.qbuffer()` 用 `len(getattr(self._env, "datas", ()))` 决定 `extrasize`（`feed.py:485`）。

**风险**：计划说动态 Feed 不进入 `Cerebro.datas/feeds/datasbyname`，由独立注册表负责创建/启动/查询/停止。如果注册表只创建对象、不 `setenvironment(cerebro)`，动态 Feed 的 `_env` 为 None：
- `_start_finish` 拿不到 `Cerebro` 的 trading calendar；
- `qbuffer` 的 `extrasize` 与静态 Feed 不同；
- 未来若需要 `getenvironment()`/store 关联，行为也不一致。

同时，不设置 `_id` 可能影响依赖 `data._id` 的诊断/缓存；不注册 `self.feeds` 是正确的（避免启动阶段打开），但要有意为之。

**建议**：

1. 在受管注册表中显式调用 `data.setenvironment(cerebro)`（或提供 `attach_environment`），但不 append 到 `self.datas/self.feeds/self.datasbyname`；`_id` 由注册表分配独立稳定 ID（可用 `instrument_id` 映射）。
2. 明确 `getfeed()`/`_maybe_add_store` 在动态模式下是否需要；若动态模式仅回测、不支持 store/live，可显式拒绝。
3. 增加测试：动态 Feed 的 `_env` 是 Cerebro、`_calendar` 正确、`qbuffer` extrasize 与静态单固定 Feed 一致；未激活前 `factory/open/read == 0`。

### F12. 能力矩阵仍不完整：`writer=True`、Timer、signals、`addindicator` 等固定-data 入口

计划 3.2 的“不支持”清单覆盖了 `runonce/preload/oldsync/optimization/multi-Strategy/account_book/live/EventFeed/cohort/channel/replay/resample/mixed timeframe/cheat-on-open/close/objcache`，但没有明确：

- `Cerebro(writer=True)` / `addwriter`：`_prepare_run` 的 writer headers 和 `runwriters` 只遍历 `self.datas`（`_cerebro/execution.py:369-390`）；动态合约 bar 不会写出，可能被误认为完整 CSV。
- `Cerebro.add_timer`：`Timer.start(self.datas[0])` 绑定固定 data0（`_cerebro/execution.py:554-562`）；动态模式是否有 Timer 语义未定义。
- `Cerebro.signals` / `SignalStrategy`：信号生成依赖固定 data；动态是否支持未定义。
- `Cerebro.addindicator` / `addobserver` / `addanalyzer`：会加在所有 strategy 上并绑定固定 `strategy.datas`；动态合约不会自动纳入。
- `Cerebro.addsizer`：sizer 的 `getsizing(data, isbuy)` 若收到动态 data，是否允许/如何缓存未定义。
- `Cerebro.addfilter` / `adddatacb`：动态 Feed 是否允许 filter/data callback 未定义。
- 自定义 `Broker`：计划只在 R2/R3 提 `BackBroker`，但未明确“仅支持 BackBroker”；自定义 Broker 的 `_execute`/`getvalue`/`getcommissioninfo` 可能不满足生命周期合同。

**建议**：R0 冻结一张 **完整能力矩阵**，每一行至少写：入口、动态模式支持/拒绝、拒绝时机（配置/run preflight/首次激活）、错误码/消息、对应 AC。不能只用 3.2 的“明确不支持”列表覆盖一部分入口。

### F13. 归档模式下 `defaultdict` 查询可能把已清理的零仓键重新创建

**源码事实**：`BackBroker.positions/long_positions/short_positions` 是 `defaultdict(Position)`（`bbroker.py:400-401`、`:434-442`）；`getposition()` 直接 `return self.positions[data]`（`:1271`），`_get_value(datas=...)` 也直接 `positions[data]`（`:1084-1090`）。`d_credit` 是 `defaultdict(float)`（`:444`）。

**风险**：计划要求归档后清理零仓键，并声称 `_get_value()` 复杂度为 O(当前持仓 + 未完成订单)。但如果用户/分析器在归档后调用 `broker.getposition(archived_data)`、`getvalue(datas=[archived_data])`，`defaultdict` 会重新创建零仓键；下一次 `_get_value` 又遍历到它，O(历史合约数) 退化，且封存壳可能被键引用。计划没有定义“归档后查询”的行为。

**建议**：

1. 归档后 `getposition(archived_data)` 返回零值但**不创建键**；或抛 `ArchivedDataAccessError`。
2. `getvalue(datas=[archived_data])` 明确返回 0 或失败，不创建键；`_get_value` 使用 `.get()` 而不是 `[]`。
3. 增加测试：归档后调用这些查询，`len(positions/long_positions/short_positions/d_credit)` 不增长。

### F14. 34 个 AC、两个大功能、六轮开发，单迭代完成风险偏高

计划把“动态 Data 生命周期”（AC52-01–26，B0–B3）和“订单历史有界归档”（AC52-27–34，B4–B6）放在同一迭代，并要求 34 个 AC 全部通过才完成。两者共享 R3 的 Broker/通知路径，但本质上是两个独立的大功能：

- 动态生命周期需要改 `Cerebro/_runnext/Strategy/lineiterator/Broker` 的调度与资源；订单归档需要改 `Order/Trade/Strategy/Broker` 的容器与持久化。两者叠加会把 R3 变成“同时改撮合、通知、持仓、订单、历史”的高风险轮次。
- 仓库既有流程强调“小轮推进、每轮只提交已验收改动”。计划虽然写了 R0–R5，但 R3 同时承担 AC52-12–17 和 27–31，实际工作量仍然很大。

**建议**：

1. 优先方案：拆成 **52-A 动态 Data 生命周期**（AC52-01–26、B0–B3）和 **52-B 订单历史有界归档**（AC52-27–34、B4–B6），各自独立完成门槛；B4–B6 可在 52-A 的 Broker 生命周期稳定后启动。
2. 若必须保留一个迭代，至少把 R3 拆成 R3a（订单/持仓/结算/封存）和 R3b（`_BoundedExBitRing`/SQLite/查询），并允许 52-A 先交付；不要用“34/34 全通过”作为 52-A 的阻塞条件。
3. 在计划中写明哪些 AC 可以独立 PASS、哪些必须联合 PASS，避免“一个聚合 PASS”掩盖未运行项。

---

## 4. 低优先级与文档准确性问题（P2）

### F15. 行号引用失真，应改为“模块 + 符号”锚点

计划第 2 节引用了多处具体行号，但与当前基线不符：

- `_cerebro/runnext.py` 的 `data0_direct_load` 快路径：计划写 424–526 行；实际在 659–770 行（`:659` 初始化，`:687-770` 快循环，`:1191-1207` 普通分支）。
- `strategy.py` 的 `_fast_simple_next`：计划写 1357–1381 行；实际 `_start` 在 1935 行，`_fast_simple_next` 在 2018 行，`_fast_simple_clock_update` 在 2028 行，`_next` 替换在 2037 行。1357–1381 行是 `_register_observer` 附近，与快路径无关。
- `brokers/bbroker.py` 的空头拦截：计划写 697–705、839–847 行；实际在 1763–1782 和 1988–2002 行。

**建议**：全部改为“文件 + 符号 + 当前 HEAD 行号（可漂移）”的形式；R0 记录实际 HEAD 后重新生成行号。行号失真本身不是架构问题，但会误导实现者去改错位置，尤其在 `runnext.py` 这种 1,528 行的大文件里。

### F16. 基线“当前 dev 最新”与 `TradeLogger` 表述需要更新

计划写“v1.2 复核基线：dev，8cc8f14c7（2026-12-09，已包含迭代 53–79）”，并说 `TradeLogger` 是“未设置旋转/有界上限的全量文件型”。当前工作树 HEAD 是 `301da2d53`，比 `8cc8f14c7` 多一个 `trade-logger` 提交；该提交已加入可选的 `max_file_bytes`/`backup_count` 旋转（`backtrader/observers/trade_logger.py:330`、`:1582-1599`），默认仍是 0（无界）。

**建议**：

1. 把“当前最新基线”改为 R0 实际记录的 HEAD，不写死 `8cc8f14c7`。
2. 把 `TradeLogger` 表述改为“默认 `max_file_bytes=0` 无界；已有 opt-in 旋转；动态模式应要求显式设置上限或拒绝”，并在能力矩阵里注明其 bar 日志只遍历固定 `self._owner.datas`（`trade_logger.py:2496-2560`），不会自动覆盖动态合约 bar。

### F17. `Cerebro.__init__`/`run`/`adddata` 的签名冻结应写死

计划只说“不新增 `ParameterDescriptor`、不污染 `cerebro_star`”，但没有明确“不得修改 `Cerebro.__init__`、`run`、`adddata` 的公开签名”。`test_cerebro_iter28_compatibility.py` 会逐项比较 baseline 的签名（`tests/unit/core/test_cerebro_iter28_compatibility.py:59-110`）；新增方法可以，但给 `__init__`/`run` 加参数会破坏门禁。

**建议**：在 4.2 和 R0 合同里明确：动态/历史入口只通过新增方法（`configure_history_policy`、`add_dynamic_universe`）配置；`__init__`/`run`/`adddata` 签名不变；新增模块级导入必须用 `_` 前缀私有别名。

### F18. 运行中查询的“查询条件哈希”需要跨进程稳定

计划 6.4.2 说分页游标绑定“查询条件哈希与固定读快照水位”。Python 内置 `hash()` 对字符串默认随机化（`PYTHONHASHSEED`），跨进程/重启不可复现；如果游标里存的是内置 hash，跨进程翻页可能失效。

**建议**：明确使用 canonical JSON（字段排序、类型规范化）+ SHA-256，或把完整过滤条件序列化进游标并校验；增加“新进程用同一游标继续翻页”的测试。

### F19. B1 一合约一文件的 FD 预算需要叠加 OS `RLIMIT_NOFILE`

计划 B1 允许“一合约一文件”并给出“句柄 ≤ 当前需读取 Feed 数 + 16”。1,000 个活跃合约意味着约 1,000 个打开文件；不同 macOS/Linux 会话的 `ulimit -n` 可能只有 256/1,024。计划没有要求 preflight 检查 `RLIMIT_NOFILE`，也没有说明超限时是失败还是切换分片布局。

**建议**：B1 启动前读取 `resource.getrlimit(RLIMIT_NOFILE)`；若 soft limit 小于预算，记录并失败或改用分片布局；验收记录里写明实际 limit。当前本机 `ulimit -n` 很高，但计划不能假设所有环境如此。

### F20. `qbuffer` 与 `_stage2` 的顺序应与现有 `_start → qbuffer` 一致

正常 `Strategy` 启动顺序是 `strat._start()`（内部 `_stage2()`）之后，`_prepare_run` 再对每个 strategy 调用 `strat.qbuffer(self._exactbars, ...)`（`backtrader/_cerebro/execution.py:535-549`）。计划 6.1 写“应用 `qbuffer(savemem=1)` 并执行作用域局部 `_stage2()` 切换”，语序上像是先 qbuffer 再 stage2。两者顺序可能影响 `LineBuffer.maxlen` 与 line operator 的 stage 状态。

**建议**：明确“先完成 scope 的 `_stage2()`，再 `qbuffer(savemem=1)`”，与正常 Strategy 顺序一致；若确实需要反过来，必须给出原因和测试。

### F21. `select_active_data` / `notify_data_state` 的事件 schema 未冻结

计划只给了方法名：`get_active_data(instrument_id)`、`get_dynamic_data_status(instrument_id)`、`select_active_data(...)`、`notify_data_state(event)`。没有定义：

- `select_active_data` 的过滤维度（资产类别、标的、到期月份、认购认沽、行权价区间、状态）和返回顺序；
- `notify_data_state(event)` 的字段（`instrument_id`、`from_state`、`to_state`、`at`、`reason`、`settlement`?），以及事件是否可重放/幂等；
- `get_dynamic_data_status` 的返回值是枚举、字符串还是对象；未知/归档 ID 抛什么异常。

**建议**：R0 冻结这些签名和事件 dataclass，并在 AC52-02/06 中加入“未知 ID/归档 ID/歧义代码”的正反例。否则 R2 的 API 会边写边变，示例和测试无法稳定。

### F22. `known_at` / `effective_at` 的查询语义需要防“未来信息”泄漏

计划 4.1 说“区分记录的 `effective_at` 与 `known_at`。策略不能查询当时未知的上市、退市或条款变化；目录离线建立不授予未来信息的使用权”。但计划没有定义查询 API 的过滤规则：

- 如果策略在 `t` 查询一个 `known_at <= t`、`effective_at > t` 的未来条款，是否允许看到？按字面“已知”可以，但这仍是未来信息；
- 事件调度器需要看到未来事件以推进时钟，但策略/分析器不应看到；
- 退市/最后交易/结算条款的变更可能同时有 `known_at` 和 `effective_at`，需要版本化。

**建议**：明确两类视图：
1. **策略视图**：只返回 `known_at <= t` 且 `effective_at <= t` 的当前有效记录；未来生效的条款不可见。
2. **引擎事件视图**：可以看到 `known_at <= t` 的未来事件，但只用于调度，不暴露给 Strategy/Analyzer/Observer；`notify_data_state` 只在事件生效时发出。
并在 AC52-03 中增加“未来条款不泄漏”的反例。

### F23. `TradeLogger` 的 bar 日志只覆盖固定 datas

`TradeLogger._log_bar_snapshots()` 遍历 `self._owner.datas`（`backtrader/observers/trade_logger.py:2496-2560`），动态合约不在其中。它通过 `notify_order/notify_trade` 能收到动态订单/交易，但 bar/持仓快照不会包含动态合约。计划 3.2 只笼统要求“未设置旋转/有界上限的全量文件型 TradeLogger 须拒绝或要求有界参数”，没有说明这个覆盖缺口。

**建议**：在能力矩阵中把 `TradeLogger` 写成“订单/交易通知可用；bar/持仓快照仅固定 datas；动态模式要求 `max_file_bytes>0` 且文档注明 bar 覆盖范围，或直接拒绝”。不要让用户以为 `TradeLogger` 的 bar 日志是完整动态历史。

### F24. “200 单诊断”的精确计数需要固定 fixture

计划写“202 根 bar、200 笔交替买卖完成后，Broker 保留 200 个原单，Strategy 保留 600 个 Submitted/Accepted/Completed 通知，共 800 个不同 Order，且 `_fee_correction_trades` 登记 200 条”。我用 202 根 bar、200 笔交替市价单复现时得到 `Broker.orders=200`、`Strategy._orders=597`、`_fee_correction_trades=199`；原因是最后一笔订单在尾部 bar 未完成（位置仍为 1）。这说明计数的“策略尾部条件”没有冻结。

**建议**：R0 明确 fixture 的最后持仓/最后订单状态（例如“最后一笔在最后一根 bar 前完成并平仓”或“允许最后一笔停留在 Submitted”），再冻结 200/600/800/200 的预期；否则 R0 的基线会因实现细节不同而“对不上”。

---

## 5. 验收矩阵与规模基准评审

### 5.1 AC 对用户需求的覆盖

计划的 8 条用户需求与 AC 的映射总体完整：

| 用户需求 | 计划覆盖 | 评审意见 |
|---|---|---|
| 1. 未激活只登记轻量元数据，不创建 Feed/指标/读行情 | 4.1、5.1、AC52-03/04 | 覆盖充分；需加“未激活 `factory/open/read == 0`”的计数探针 |
| 2. 激活后创建 Feed、普通指标依赖并预热 | 5.1、6.1、AC52-09 | 覆盖充分；预热物理路径需按 F5 补合同 |
| 3. 引擎只处理当前对象，不逐 bar 扫全目录 | 5.3、AC52-07/23 | 覆盖充分；需把“Broker 估值/待执行订单”扫描计数写入证据 |
| 4. 停止交易后退出信号集合，完成订单/持仓/结算/依赖/历史后释放 | 5.1、5.2、6.2、6.3、AC52-12–15 | 覆盖充分；封存壳源缓存释放需按 F4 补 |
| 5. 身份稳定，历史订单/成交/持仓/分析不因退出改变 | 4.1、AC52-02/18 | 覆盖充分；需明确 `comminfo`/显示代码身份键（F6） |
| 6. 静态小样本 + 独立经济参考 + 完整规模 | 8.1、9、AC52-18–24 | 覆盖充分；B2/B3 算术正确 |
| 7. 长期活跃 Feed 上大量下单，历史不在内存无限累计 | 6.4、AC52-27–33、B4/B5/B6 | 覆盖充分；`_BoundedExBitRing` 合同需按 F3 补 |
| 8. 完整历史可按身份/时间/游标查询，不以丢记录换低内存 | 6.4.2、AC52-30/34 | 覆盖充分；需补稳定查询哈希（F18）和归档后查询不重建键（F13） |

**AC 粒度问题**：多个 AC 仍然是“聚合项”：
- AC52-15 同时覆盖文件、分片游标、读取块、Line、指标子图、共享 bindings、Broker 零仓键、`d_credit`、专属 `comminfo`、封存壳 `_env`、强引用归零、共享依赖占用见证。一个 PASS 不能证明每一项。
- AC52-29 同时覆盖 Broker 7 个容器、Strategy 4 个容器、TradeHistory、Analyzer/Observer、写入队列。
- AC52-30 同时覆盖 `created/executed` 所有状态、全部成交片段、Trade 明细、父子/OCO/交易关联、分页水位、运行尾部/待刷盘/持久边界、新进程 `HistoryReader`。
- AC52-31 同时覆盖慢写/超时/磁盘满/事务失败/损坏/重复冲突、背压、`last_committed_seq`、`INCOMPLETE`、`runstop` 不伪造终态。

计划已经说“不能用一个聚合 PASS 覆盖未运行的行”，这很好；但 AC 本身仍是聚合的。建议在验收记录里为每个容器/失败模式建一行子证据，AC 行只汇总“全部子行 PASS”。

### 5.2 B0–B6 算术复核

| Profile | 计划数字 | 复核 |
|---|---|---|
| B0 | 100 合约、峰值 10 活跃 | 合理；smoke 不作为规模/性能证明 |
| B1 | N=1,000/10,000/100,000；1,000 合约预热 100 分钟格，测 1,000 格 | 合理；目录大小不进热点，比值门槛有意义 |
| B2 | 2,500 session 每日 40 合约、每合约 25 日 bar → 100,000 合约、2,500,000 bar、峰值 1,000 | 算术正确；2,608 weekdays 覆盖 2016-01-04..2025-12-31 正确；第 2,501–2,524 session 收尾 24 日，最后一批满 25 bar 正确 |
| B3 | 16 日每日 200 合约、每合约 5 日 × 240 分钟 → 3,200 合约、3,840,000 bar、峰值 1,000 | 算术正确；20 日区间内全部退出 |
| B4 | Q=10,000/100,000/1,000,000；每单 1 成交；3Q 通知；Q/2 闭合 Trade；费用 Q×0.01 | 算术正确；Q+2 bar 足够（考虑订单次 bar 成交） |
| B5 | 2 单 × 100,000 单位、每 bar 1 单位 → 200,000 片段、1 个闭合 Trade、200,004 bar | 算术正确；买完再卖保证一个 Trade |
| B6 | 10,000 组 3 单 bracket + 10,000 组 2 单 OCO = 50,000 单 | 算术正确 |

**资源门槛评价**：
- 2 GiB 进程 RSS、目录 ≤128 MiB、封存壳存量归零、FD 预算、缓存格数、RSS 增量 ≤max(64 MiB, 20%)、B4–B6 的 4,096 订单/8,192 明细/32 MiB 缓存/64 MiB SQLite 页缓存，方向正确且可验收。
- 但 F2/F3/F4/F8 未闭合时，其中一些门槛（尤其 B2 封存壳、B4/B5 明细有界、B4 2 GiB）可能“设计上就达不到”。建议在 R0 先用小样本证明这些上限可达，再进入 B2–B6。
- B1 的 1.20/1.25 比值门槛需要固定机器、解释器、目录、数据布局；计划已写了，但还应把 `ulimit -n`、CPU 频率/负载、`PYTHONHASHSEED` 等环境指纹写入证据。

### 5.3 正确性参考
- “小样本静态基准 + 独立经济账本 + 反事实扰动 + 归档开/关配对”是正确的方法，优于只比最终收益。
- 建议补充：
  1. 动态 vs 静态的 `notify_order/notify_trade` 回调**参数级**配对，不只最终账户；
  2. `data.datetime[0]`/`data.close[0]` 在 `notify_order`/`notify_trade` 中的值配对（防止动态提前推进固定指标导致回调可见值差异）；
  3. `order.executed.iterpending()` 在回调内的逐片段配对；
  4. 归档开/关配对要包含“外部持有通知副本”场景（否则 F3 的 pin 行为未覆盖）。

---

## 6. 实施顺序与 R0 准入建议

### 6.1 建议的 R0 退出条件（在现有 R0 之上追加）

R0 不应只是“写合同文档”，而应产出可执行反例/探针，至少包括：

1. **Scope owner 探针**：用真实 `SMA/EMA/递归/嵌套` + 顶层 `LineActions` 证明 owner/clock/注册/只推进一次；若选 `LineIterator` 子类方案，先写最小原型。
2. **固定标的窗口守卫**：固定 QBuffer 窗口 8、动态需求 20，启动前失败；运行后固定 `len/array/lencount/idx` 不变。
3. **Ring 属性测试**：`addbit/clone/consume/trim/re-clone` 序列；原单 `p2<=base` 返回空；未消费副本不被越过；外部通知副本 pin 住窗口并有文档/测试。
4. **Seal 探针**：CSV/PandasData/分片 reader 归档后无 `ndarray/DataFrame/deque/打开文件`；源 DataFrame/数组可被 `weakref` 回收。
5. **Warmup 回放原型**：SMA/EMA/递归/嵌套的首个有效值与时间；固定历史不足时失败。
6. **门禁**：`test_cerebro_iter28_compatibility.py` 与 `test_qbuffer_minbuffer_retention.py` 通过；`Cerebro` 仍 19 描述符、`cerebro_star` 不变。
7. **能力矩阵**：F12 的每个入口有支持/拒绝/错误消息/AC。
8. **`exactbars=1` 快路径反例**：单固定 Feed、无固定指标、`stdstats=False`、200 单，禁用快路径后不崩溃；当前基线该场景会触发 QBuffer `IndexError`（见附录 A）。

### 6.2 轮次建议

- **R0**：合同 + 上述 8 个探针；不写生产实现。
- **R1**：目录/惰性源；先做 B0/B1 小样本。
- **R2**：引擎/指标接入；先做单固定标的 + 1 个动态合约 + SMA5，再扩到跨标的依赖/预热。
- **R3a**：订单/持仓/结算/封存壳；先做无仓退出、提前平仓、`Order.Close` 最终 bar、开放挂单收尾。
- **R3b**：`_BoundedExBitRing` + SQLite + 查询；先做 B5 单 Partial 单，再做 B4 百万单。
- **R4**：配对/回归/安装。
- **R5**：B2/B3/B4–B6 规模。

如果保留单迭代，至少允许 R3a 先独立验收；不要让 52-A 的动态生命周期被 52-B 的百万订单门槛阻塞。

---

## 7. 总体结论

**结论：有条件通过（需修订为 v1.3 后进入 R0）。**

- **可以保留的部分**：目标场景、状态机、同刻六阶段、双层封存、SQLite 归档、静态小样本 + 独立账本 + 规模基准、对静态模式回归和 iter28 门禁的约束。这些是高质量的架构设计。
- **必须先修的部分**：F1–F5（owner 协议、`minbuffer` 重置、ring 语义、封存壳源缓存、预热回放路径）。这五项不是“实现细节”，而是会让 R2/R3 返工的合同缺口。
- **建议同步修的部分**：F6–F14（comminfo 身份键、stdstats 默认 observer、SQLite temp_store、`Order.Close` final bar、`run()` 空 datas、动态 Feed 环境语义、能力矩阵、归档查询反泄漏、范围拆分）。
- **文档修整**：F15–F24（行号、基线/TradeLogger、签名冻结、查询哈希、FD、qbuffer 顺序、事件 schema、known_at 语义、TradeLogger bar 覆盖、200 单 fixture）。

按当前 v1.2 直接开发，最可能的失败模式是：
1. 动态指标没有真正挂到 scope，R2 出现“指标有时对、有时不推进”；
2. 固定标的被 `minbuffer` 静默 reset，AC52-18 配对失败但难以定位；
3. `_BoundedExBitRing` 在长 Partial 单上出现负索引/错位，B5 无法通过；
4. 封存壳仍持有 `_df_values`，B2 RSS 不达标；
5. 预热回放实现成“复制指标数学”或“推进全局时钟”，AC52-09/18 失败。

修订上述 P0/P1 后，这个计划具备进入 R0 的条件；当前版本更适合作为“架构方向文档”，而不是“可执行合同”。

---

## 附录 A：本次实际运行的验证与探针

### A.1 计划依赖的门禁测试

```bash
"$BOX_AGENT_PYTHON" -m pytest -q \
  tests/unit/core/test_cerebro_iter28_compatibility.py \
  tests/unit/core/test_qbuffer_minbuffer_retention.py
```

结果：**全部通过**。这确认了当前基线仍满足：
- `vars(bt.Cerebro)` 恰好 19 个 `ParameterDescriptor`；
- `cerebro_star` 与冻结 baseline 一致；
- QBuffer 的 `[-1]` 最小保留行为未被破坏。

### A.2 `DynamicIndicatorScope` 最小协议探针

用 `FakeScope`（`datas/data/_clock/_lineiterators/addindicator`）在 `OwnerContext.set_owner(scope)` 下创建 `bt.ind.SMA`：

```text
sma owner: MinimalOwner
sma._owner is scope: False
sma._clock: MinimalClock
```

结论：计划第 6.1 节的“最小 owner 协议”不足以让当前框架识别 scope；必须改为真实 `LineIterator` 子类或显式 owner/注册方案。

### A.3 `exactbars=1` 单固定标的快路径反例

使用 202 根 bar 的合成 `PandasData`，`Cerebro(stdstats=False, exactbars=1, preload=False, runonce=False)`，无固定指标，200 笔交替市价单：

```text
IndexError: deque index out of range
  strategy.py:1620 in _clk_update
  strategy.py:182 in _set_current_datetime
  linebuffer.py:841 in __setitem__
  ...
  runnext.py:1468 in _runnext -> single_runstrat_next()
  strategy.py:1679 in _next_fast_simple -> Strategy._next(self)
```

同一场景加一个 `SMA(period=5)`（使 `_fast_simple_next` 为 False）后运行成功：`Broker.orders=195`、`Strategy._orders=582`。这说明：
- 计划的“单固定标的 + 动态模式必须禁用 `_fast_simple_next`/`data0_direct_load`”是必要的；
- 当前基线的快路径在 `exactbars=1` + 通知回退到 `Strategy._next` 时存在 QBuffer 边界缺陷；
- R0 应把该场景固化为失败反例，R2 修复后作为回归。

### A.4 200 单留存结构探针

`exactbars=0`、202 根 bar、200 笔交替市价单：

```text
Broker.orders = 200
Strategy._orders = 597
_fee_correction_trades = 199
_trades 中 Trade 实例 = 100
position = 1
DataFrame 仍被 data.p.dataname 引用 = True
```

结构上与计划一致；精确计数受尾部订单是否完成影响。R0 应冻结 fixture 后再固定 200/600/800/200 的预期。

---

## 附录 B：建议的 v1.3 修订清单

| 编号 | 修订项 | 计划位置 | 优先级 |
|---|---|---|---|
| 1 | `DynamicIndicatorScope` 改为真实 `LineIterator` 子类或显式 owner/注册；补顶层 `LineActions` 独立推进 | 6.1 | P0 |
| 2 | 固定标的窗口守卫；禁止共享 `minbuffer`，不足则启动前失败 | 6.1、AC52-10 | P0 |
| 3 | `_BoundedExBitRing` 共享对象/绝对序号/空区间/副本 pin/`__len__` 语义 | 6.4.3、AC52-28 | P0 |
| 4 | per-feed `seal()` 钩子；清空 `p.dataname/_df_values/_dt_dtnum/_barstack/_barstash/_calendar` 等 | 6.3、AC52-15 | P0 |
| 5 | 预热回放路径 A 的物理数据/窗口/固定历史取值合同 | 6.1、AC52-09 | P0 |
| 6 | `comminfo` 用 `instrument_id`/唯一键；显示代码与身份分离 | 4.1、6.2 | P1 |
| 7 | `stdstats=True` 默认 observer 拒绝/剥离；能力清单 | 3.2、AC52-01 | P1 |
| 8 | SQLite `temp_store`/checkpoint/查询峰值预算 | 6.4.2、B4 | P1 |
| 9 | `Order.Close` final bar 的显式执行机制 | 5.2、AC52-12 | P1 |
| 10 | `run()` 空 datas 前 dynamic preflight | 5.2、AC52-01 | P1 |
| 11 | 动态 Feed `setenvironment`/`_id`/feed 语义 | 4.1、6.1 | P1 |
| 12 | 完整能力矩阵（writer/Timer/signals/addindicator/sizer/filter/custom Broker） | 3.2 | P1 |
| 13 | 归档后 `getposition/getvalue` 不重建 defaultdict 键 | 6.2、AC52-15 | P1 |
| 14 | 52-A/52-B 拆分或 R3a/R3b 分轮 | 7、11 | P1 |
| 15 | 行号改为符号锚点 | 2 | P2 |
| 16 | 基线 HEAD/TradeLogger 表述更新 | 头部、2 | P2 |
| 17 | `__init__/run/adddata` 签名冻结写死 | 4.2、R0 | P2 |
| 18 | 查询条件 canonical hash | 6.4.2 | P2 |
| 19 | B1 `RLIMIT_NOFILE` preflight | 9.2 | P2 |
| 20 | `_stage2` 在 `qbuffer` 前的顺序 | 6.1 | P2 |
| 21 | `select_active_data`/`notify_data_state` schema | 4.2 | P2 |
| 22 | `known_at/effective_at` 策略视图 vs 引擎视图 | 4.1、AC52-03 | P2 |
| 23 | `TradeLogger` bar 只覆盖固定 datas 的文档化 | 3.2 | P2 |
| 24 | 200 单 fixture 精确计数 | 2、R0 | P2 |

---

## 附录 C：评审边界声明

- 本文只评审该迭代计划与对应源码；没有把同级 `评审文档-senseNova.md`、其他迭代计划或历史验收文档作为输入。
- 本文的“属实/不属实”只针对源码结构事实；不表示动态 Data 或订单归档功能已经实现或验收。
- 本文的“建议”是评审建议，不替代 R0 合同冻结；R0 仍应在实际 HEAD 上重新记录基线、已有工作区修改和门禁结果。

---

*评审文档结束。*
