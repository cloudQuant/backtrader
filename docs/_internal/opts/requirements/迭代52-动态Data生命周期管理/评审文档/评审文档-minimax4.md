# 迭代52「动态 Data 生命周期管理」迭代计划评审

- 评审对象：[迭代计划.md](迭代计划.md)（v1.2，2026-12-09）
- 评审日期：2026-12-09
- 评审基线：仓库 `dev`，实际 `HEAD = 301da2d53bc63e314085e20e6e7ad702ec284b98`
- 评审范围：仅本迭代计划 + 对应源码。按要求**未读取**任何其他评审文档。
- 文档状态：`REVIEW_ONLY`。本评审不构成功能验收，不改变计划中任何 `NOT_RUN` 状态。

---

## 0. 结论摘要

计划整体方向正确、覆盖面完整，AC52-01–34 的编号与 R0–R5 轮次映射无遗漏、无重复（已逐项核对）。第 2 节对当前源码的**大部分实质性断言经核实成立**，包括 19 个 `ParameterDescriptor` 门禁、单源短路快路径、`_ocos` 从不清理、`TradeHistory` 持有 `Order` 强引用、`_fee_correction_trades` 只增不减、`positions` 全键扫描、`Order.Close` 依赖下一根 bar、`OptionPremiumCommInfo` 空头硬拒等关键事实。B2/B3/B4/B5/B6 的算术全部自洽（已实算）。

但存在 **4 个阻断级问题**、**7 个高危问题**和若干中低危问题，必须在 R0 冻结前修正，否则 R2/R3 会在实现期返工，或使 AC52-29 / AC52-33 / AC52-18 在第一次实跑时必然失败。

| 级别 | 数量 | 关键项 |
|---|---|---|
| 阻断（BLOCKER） | 4 | `minbuffer` 会 `reset()` 共享固定标的缓冲；归档检查点未锚定 `Strategy.clear()`；`_fee_correction_trades` 可清理判据未定义；B4/B5 冻结账本与框架默认佣金语义差 100 倍 |
| 高（HIGH） | 7 | 基线 commit 已过期；行号全部失准；`bindings`「禁止 vs 记录移除」自相矛盾；6 阶段顺序实为重排而非扩展；跨源指标 `_clock` 归属未定；R2 遗漏 `registry.py`/`lifecycle.py`；`_runnext.py` 已 1528 行与"不继续膨胀"冲突 |
| 中（MEDIUM） | 11 | 见 §3、§4 |
| 低（LOW） | 6 | 见 §3、§4 |

---

## 1. 阻断级问题（BLOCKER）

### BLOCK-01 `minbuffer` 增长会 `reset()` 共享固定标的的缓冲，计划的缓解条件方向错误

计划 §6.1「跨固定标的依赖的零残留保护」第 3 条写：

> 窗口保护：动态指标在 `qbuffer` 阶段若对输入源调用 `minbuffer(size)`，对共享固定标的**只能单调不减**（或要求固定标的预先声明足够窗口上限），归档单个动态合约时**严禁清空、重置或缩小**共享固定标的及其指标的缓存。

**「只能单调不减」恰恰不能防止破坏。** 实测 `backtrader/linebuffer.py:586-605`：

```python
def minbuffer(self, size):
    if self.mode != self.QBuffer or self.maxlen >= size:
        return
    self.maxlen = size
    self.lenmark = self.maxlen - (not self.extrasize)
    self.reset()          # ← 破坏性
```

`reset()`（`linebuffer.py:490-555`）在非 runonce 分支会执行 `self.array = array.array("d")`、`self.lencount = 0`、`self.idx = -1`，即**清空该 LineBuffer 已缓冲的全部数据**。而 `LineIterator.qbuffer`（`lineiterator.py:2196`、`2204`）会遍历 `self.datas` 调 `data.minbuffer(self._minperiod)`：

```python
for data in self.datas:
    data.minbuffer(self._minperiod)
```

计划 §6.1 明确允许动态指标只读引用固定标的（`underlying.close` / `self.underlying_sma`），因此这些跨源动态指标的 `datas` 必然包含共享固定标的，`qbuffer` 必然对其调用 `minbuffer`。**只要某个动态合约的指标 minperiod 大于共享标的当前 `maxlen`，共享固定标的的缓冲就会被清空**，导致固定标的与所有其他合约的指标在该 bar 读到空值。

- 计划把「单调不减」当作保护条件，但单调增长正是触发 `reset()` 的唯一路径。
- 括号里的备选「要求固定标的预先声明足够窗口上限」才是正确方向，却只是可选的「或」。

**修正要求**：把规则收紧为——共享固定标的及其指标的 `maxlen` 必须在**任何动态作用域构建之前**一次性预声明到位；运行期**禁止**对共享固定标的产生任何 `minbuffer` 增长（不仅是禁止缩小）。并新增一条构建期能力检查：动态指标所需窗口 > 共享固定标的已声明窗口 → 在 `WARMING` 推进前拒绝（对齐 §6.1「显式依赖检查须在进入 WARMING 推进前完成」）。AC52-10 需增加正反例：反例为「后到的动态合约 minperiod 超过共享标的已声明窗口」必须报能力错误而非静默 reset。

### BLOCK-02 归档检查点未锚定 `Strategy.clear()`，AC52-29/AC52-33 必然失败

计划 §5.3 阶段 6 写「在本步全部同步回调和迭代结束后，清理已确认持久化的终态 Order/通知/闭合 Trade/已消费执行片段」；§6.4.1 写「本轮同步消费者全部完成」。两处都**没有点名 `Strategy.clear()`**。

实测 `backtrader/strategy.py:2244-2251`：

```python
def clear(self):
    self._orders.extend(self._orderspending)
    self._orderspending = []
    self._tradespending = []
```

`clear()` 在 `Strategy._next` 末尾（`strategy.py:1729-1730`、`1754-1755`、`1841-1842`）被调用，是 `_orders` 唯一增长点。若归档在 `clear()` 之前执行，已归档的通知副本会被 `clear()` 重新 `extend` 进 `_orders`，重新形成强引用。§9.3 的「已归档的 `Order`/通知/闭合 `Trade`/旧执行片段存量为零」与 AC52-29 因此无法成立。

**修正要求**：阶段 6 明确写「归档检查点位于 `Strategy.clear()` 之后」；并规定归档模式下 `clear()` 不得把已归档通知再 append 进 `_orders`（需要 `clear()` 的归档感知分支，或在 `clear()` 之后紧接一次归档清扫）。同时在 §5.3 补上现状顺序：`strat._next()` 内部顺序为 `_clk_update()`（推进指标）→ `_notify()`（投递 `notify_order`/`notify_trade`）→ `next()` → `_next_analyzers` → `_next_observers` → `clear()`。

### BLOCK-03 `_fee_correction_trades` 的「无在途修正依赖」判据未定义，在 BackBroker 回测中永远无法判定为可清理

计划 §6.4.3 第 2 条要求清理「`_fee_correction_trades`（`order.ref -> Trade`）与 `_fee_corrections_applied`（`order.ref -> seq`）中对应已归档订单且**无在途修正依赖**的条目」；§9.3 要求「已归档无依赖订单键存量为零」。但计划全文没有定义「无在途修正依赖」。

实测（`backtrader/strategy.py`）：

- 写入点 `3195`、`3222`：`self._order_last_trade()[order.ref] = trade`，在 `_addnotification` 的 trade 更新路径中**无条件执行**；
- `_order_last_trade()`（`3247-3253`）docstring 明确语义为「`order.ref -> Trade` this order last updated (for fee corrections)」；
- `_apply_fee_corrections`（`3255-3299`）在 `order.info["fee_corrections"]` 不存在时**直接 return**，`_fee_corrections_applied` 不推进。该 info 只由 gateway/service broker（`ServiceRecoveryBrokerMixin._apply_fee_only_correction`）产生。

**实测（200 单 BackBroker 回测）**：`_fee_correction_trades` = 200，`_fee_corrections_applied` = **0（空字典）**。

若实现把「无在途依赖」判定为「`applied[ref]` 已覆盖全部 corrections」，则 B4/B5/B6（全部使用 `BackBroker`）中的 100,000 条映射**永远不可清理**，AC52-29 与 §9.3 门槛直接失败。

**修正要求**：R0 冻结判据，至少覆盖——（a）`order.info` 无 `fee_corrections` 键 → 无依赖，可清理；（b）有键且 `applied[ref] >= max(sequence)` → 无依赖；（c）有键但未覆盖 → 保留并计入「有原因的活动关系」计数。同时在 §2 诊断中补一句：`_fee_correction_trades` 由 trade 更新路径无条件写入，**与是否发生费用修正无关**，因此它是所有回测的普遍泄漏路径，不只出现在有 gateway 的场景。

### BLOCK-04 B4/B5 冻结账本与框架默认佣金语义相差 100 倍

计划 §9.1 B4 写「价格100、每次成交费用0.01」，§9.3 写「B4 固定全部 OHLC=100、初始现金 100,000,000、乘数 1、股票式现金记账、Market 订单和 `checksubmit=True`…**累计费用应精确为 `Q × 0.01`**」。B5 同样写「每单位成交费用0.01」。

实测链路：

- `BackBroker.setcommission`（`backtrader/broker.py:281-300`）默认 `percabs=True`、`commtype=None`；
- `CommInfoBase.__init__`（`backtrader/comminfo.py:150-159`）在 `margin` 为空时把 `commtype` 推导为 `COMM_PERC`；
- `_getcommission`（`comminfo.py:326-335`）：`COMM_PERC` 分支返回 `abs(size) * commission * price`。

**实测复现**（`setcommission(commission=0.01, mult=1, stocklike=True)`、price=100、size=1）：

```
comminfo class CommInfoBase commtype 0 percabs True commission param 0.01 stocklike True mult 1.0
getcommission(1,100) = 1.0
fills 200 sum comm 200.0 unique comms {1.0}
```

即每笔 **1.0**，合计 `Q × 1.0`，而非计划写的 `Q × 0.01`。要得到 `Q × 0.01`，必须显式传 `commtype=CommInfoBase.COMM_FIXED`（则 `_getcommission` 返回 `abs(size) * commission`），或把 `commission` 设为 `0.0001`。

**修正要求**：R0 必须把 B4/B5 的完整 `setcommission(...)` 参数串（含 `commtype`、`percabs`、`stocklike`、`mult`）写进 fixture 并冻结；§9.3 的预期账本随之改为与实际口径一致。计划已要求「以整数分/最小货币单位精确核对」，这一点是对的，应保留。

---

## 2. 高危问题（HIGH）

### HIGH-01 计划基线 commit 已过期，且新 commit 直接影响其 Observer 合同

计划 v1.2 声称「基于当前 `dev` 最新基线（`8cc8f14c7`，已合入迭代 53–79）」。实际 `HEAD = 301da2d53`（`perf(trade-logger): add opt-in live log rotation, change-driven throttling, and non-LineSeries valuation guard`），比计划基线**多一个 commit**，且该 commit 恰好落在计划 §3.1/§9.3 的 TradeLogger 合同上。

实测 `backtrader/observers/trade_logger.py:328-335`：

```python
# Opt-in live-mode file rotation & periodic channel throttling.
# Defaults preserve 100% legacy backtest behavior.
"max_file_bytes": 0,
"backup_count": 1,
"position_log_on_change_only": False,
"position_heartbeat_seconds": 0.0,
"value_log_interval_seconds": 0.0,
"bar_log_min_interval_seconds": 0.0,
```

实现 `1583-1599`：仅当 `max_file_bytes > 0` 才使用 `RotatingFileHandler(maxBytes=..., backupCount=...)`，否则退回无上界 `logging.FileHandler`。内存侧另有 `report_max_records: 100`（`351`）。

**修正要求**：§2 基线改为 `301da2d53` 并注明复核时点；§3.1 与 §9.3 的「未设置旋转/有界上限的全量文件型 `TradeLogger` 须由启动前能力检查明确拒绝」应直接点名参数 `max_file_bytes` / `backup_count` / `report_max_records`，而不是泛指「旋转」。

### HIGH-02 第 2 节与 §6.2 的行号引用全部失准

R0 退出条件要求「记录实施时 `HEAD` 基线」且 §7 要求「实施前先核查现有模块行数与职责边界」，但计划自身给出的行号与当前源码不符：

| 计划引用 | 计划位置 | 实际位置 |
|---|---|---|
| `_cerebro/runnext.py`（424–526行）= `data0_direct_load` | §2 表 | 实际 `data0_direct_load` 在 `659-722`、`1191-1207`；424–526 落在上一方法尾部与 `def _runnext`（435）开头 |
| `strategy.py`（1357–1381行）= `_fast_simple_next` | §2 表 | 实际 `_next_fast_simple_direct_clock` 在 `1732`，`_fast_simple_next` 赋值在 `2018-2038`；1357 附近是 `_getminperstatus` |
| `brokers/bbroker.py`（697–705、839–847行）= `getpremiumvalue` 空头拒绝 | §2 表 | 实际在 `1763-1771` 与 `1988-1996`；697-705 是 `_iter_dual_side_positions` |

**修正要求**：R0 落地的基线诊断单测应记录符号名 + 行号双重锚点，并在计划中改为引用符号名（行号易随 commit 漂移）。

### HIGH-03 §6.1 `bindings`「禁止注入」与「记录后移除」自相矛盾，且框架无解绑 API

计划 §6.1 第 2 条同一句里先写：

> 构建期扫描子图：**禁止**动态节点向固定标的/固定指标的 `LineBuffer.bindings` 注入永久正向绑定（若某个复合指标构造时在共享 Line 上触发了 `addbinding`，作用域须**记录并在合约归档时精确移除**该绑定）

「禁止注入」与「记录并移除」不能同时成立——若真禁止，跨源复合指标根本无法工作；若允许并移除，则第一条应删除。

同时实测：框架**没有任何解绑 API**（全仓无 `delbinding`）。`addbinding`（`linebuffer.py:1114-1124`）：

```python
def addbinding(self, binding):
    self.bindings.append(binding)
    binding.updateminperiod(self._minperiod)
```

`bindings` 是普通 `list`（`linebuffer.py:340`），`bind2lines`（`1176-1189`）只增不删。**并且 `bindings` 在每 bar 的写入路径上被消费**（`linebuffer.py:845-848`、`901-902`，非仅 `oncebinding`），因此计划「防止固定标的每根 bar 遍历十万个死绑定」的担忧**成立且是真实开销**——同时意味着未及时移除的绑定会让框架持续向已归档指标行写入值。

另需注意 `addbinding` 的副作用 `binding.updateminperiod(self._minperiod)` 是 `max()` 单调（`lineroot.py:124-130`），**不可逆**。移除绑定不会回退依赖方的 minperiod——归档时依赖方已销毁，故影响有限，但计划应显式说明这一不可逆性，避免实现者误以为需要"回滚 minperiod"。

**修正要求**：二选一并写清；给出移除的精确实现约束（从共享 `line.bindings` 中按对象身份 `remove`，并处理 `set()`/`__setitem__`/`oncebinding` 三个消费点）；补一条不变式检查：归档后共享固定标的 `bindings` 中不得残留任何指向已归档子图的项，且计数为零（AC52-15 已部分覆盖，需写明计数口径）。

### HIGH-04 §5.3 的 6 阶段顺序实为对现有循环的「重排」，计划未声明

计划 §5.3 写「在现有 Cerebro `_runnext` 事件循环内**扩展**受管阶段…不建立另一个独立时间循环」。但实测正常 `_runnext` 每 bar 顺序为：

```
data.next()（runnext.py ~1021）
  → 时间对齐（1311 / 1320）
  → self._datanotify()（1329）
  → cheat-on-open: strat._next_open()（1345）
  → broker_next()（1369）
  → 排空 broker.notifs → owner._addnotification()（1371-1385）
  → strat._next()（1475），其内部：
       _clk_update() 推进指标 → _notify() 投递 notify_order/notify_trade
       → next() → _next_analyzers → _next_observers → clear()
  → self._next_writers()（1481）
  → self._datanotify()（1485）
  → self._storenotify()（1491）
```

实测事件序（`notify_order` 与 `next` 的相对顺序）已验证：通知在同 bar 的 `next()` **之前**投递。

计划 6 阶段把「推进指标」放在阶段 2（**撮合之前**），而现状是撮合之后。阶段 4「投递通知给同步消费者」与现状一致（撮合后、策略前）。因此阶段 2/3 的相对顺序是**重排**而非扩展。

分析上该重排对固定路径应等价（`BackBroker` 只读原始 data 线，不读指标线），但这是需要证明的结论，不是可以默认的前提。

**修正要求**：
1. §5.3 明确写出「阶段 2 与阶段 3 的相对顺序与现状相反，属于重排」，并给出等价性论证要点（broker 不读指标线）+ 由 AC52-18/AC52-32 实测兜底；
2. 给出每个阶段的**具体挂载点**（现有循环的哪个调用之间），而不是只给抽象阶段；
3. 补上现状中计划未提及的 `_next_writers` / `_storenotify` / 末尾 `_datanotify` 三个步骤的归属阶段。

### HIGH-05 跨源动态指标的 `_clock` 归属未定，会被框架绑到固定标的

计划 §6.1 允许动态指标只读引用固定标的（`underlying.close`、`self.underlying_sma`），并要求「收集整棵普通 Indicator/LineActions 子图并**绑定真实动态源时钟**」。但实测 `lineiterator.py:1706-1724`（`addindicator`）：

```python
if not hasattr(indicator, "_clock") or indicator._clock is None:
    if hasattr(indicator, "datas") and indicator.datas:
        indicator._clock = indicator.datas[0]     # ← 第一个输入
    ...
source_clock = _line_like_source_clock(indicator._clock)
if source_clock is not None:
    indicator._clock = source_clock
```

若动态指标的第一个输入是共享固定标的，`_clock` 会被绑到固定标的，指标将按**固定标的的节奏**推进，而不是按动态合约的激活/新鲜度推进。计划没有说明如何在构造后覆盖 `_clock`，也没有说明覆盖后 `_clk_update` / `once_via_next` 的语义如何保持。

**修正要求**：R0 冻结跨源指标的时钟归属规则——（a）是覆盖为动态 data，还是（b）保留固定标的时钟但由受管作用域决定是否推进；同时明确「动态合约本步无新 bar 但固定标的有新 bar 时，跨源指标是否推进」并给出理由（§5.3 阶段 2 已提到「依赖的固定标的有新 bar 且作用域规则要求同步」，但未定义该规则）。AC52-09/AC52-10 需增加跨源指标的时钟正反例。

### HIGH-06 R2 改动位置清单遗漏 `_cerebro/registry.py` 与 `_cerebro/lifecycle.py`

计划 §4.1 要求「动态 Feed 不调用普通 `Cerebro.adddata()`，不追加到 `Cerebro.datas/feeds/datasbyname`；其创建、启动、ID 查询和停止由独立的受管注册表负责」。但 §7 R2 的「主要改动位置」只列 `cerebro.py`、`_cerebro/execution.py`、`_cerebro/runnext.py`、`strategy.py`、`lineiterator.py`、`data_lifecycle/engine.py`。

实测：

- Data 注册表在 `backtrader/_cerebro/registry.py:412-441` 的 `adddata` 维护：
  ```python
  self.datas.append(data)
  self.datasbyname[data._name] = data
  if feed and feed not in self.feeds:
      self.feeds.append(feed)
  ```
  同模块还有 `addstore`(358)、`addwriter`(369)、`addsizer`(374)、`addanalyzer`(391)、`addobserver`(395)、`addstrategy`(574)、`add_timer`(181)。
- 运行期启停在 `backtrader/_cerebro/lifecycle.py`：`RunLifecycleMixin`（62），`_begin_run`(65)、`_open_run_scope`(108)、`_end_run`(144)、`runstop`(181)、`request_stop`(209)、`create_stop_request`(224)、`is_running`(250)、`wake_live_bar_cohort`(160)、`_record_live_bar_cohort_winddown`(86)。

计划 §6.3/AC52-16 要求 `runstop()` 的确定性清理与资源关闭，这必然落在 `lifecycle.py`；受管注册表与 `datasbyname` 的隔离必然要碰 `registry.py`。

**修正要求**：R2/R3 改动位置补上 `_cerebro/registry.py`（受管注册表与固定 datas 的隔离）和 `_cerebro/lifecycle.py`（`runstop`/`_end_run` 的归档排空与资源关闭），并明确「动态模式不得污染 `Cerebro.datas/feeds/datasbyname`」由哪一侧断言。

### HIGH-07 `_cerebro/runnext.py` 已 1528 行，与「不继续膨胀」冲突

计划 §7 写「遵守迭代 28 将 `cerebro.py` 保持为精简门面的拆分原则，新增逻辑放入独立子包并通过私有别名接入 `_cerebro/`，**不把大段实现塞回 `cerebro.py` 或继续膨胀 1,500+ 行的 `_cerebro/runnext.py`**」。

实测 `_cerebro/runnext.py` 已经是 **1528 行**（`cerebro.py` 1038 行、`strategy.py` 5513 行、`linebuffer.py` 3735 行、`lineiterator.py` 3019 行）。同时计划 §5.3 要求在该循环内插入 6 个受管阶段。

**修正要求**：R2 给出可执行的体积约束——受管阶段控制器实现在 `data_lifecycle/engine.py`，`runnext.py` 只增加有限个（建议 ≤6 个）委托调用点，并冻结 `runnext.py` 的行数上限（建议 ≤1600）；否则与迭代 28 的精简门面原则直接冲突。

---

## 3. 中危问题（MEDIUM）

### MED-01 `exactbars` 的源码入口引用错误

§2 表把 `backtrader/feeds/pandafeed.py` 列为 `exactbars` 相关入口。实测 `pandafeed.py` 内**没有任何** `exactbars` / `savemem` / `qbuffer` / `minbuffer` 实现（仅 `PandasDirectData`:39、`PandasData`:131）。`exactbars` 实际在 `cerebro.py:438`（参数）、`788-792`（`self._exactbars = int(self.p.exactbars)`；非 0 时强制 `_dorunonce=False` 且 `_dopreload = _dopreload and _exactbars < 1`）、`969`，`_cerebro/execution.py:385`（`if self._exactbars < 1: # datas can be a full length`）与 `548`（`strat.qbuffer(self._exactbars, replaying=self._doreplay)`），以及 `linebuffer.py`。

### MED-02 `_user_minperiod` / `_resolved_secondary_clock` 的定义位置不在 `strategy.py`

§2 表把它们列为 `strategy.py` 的状态。实测：`_user_minperiod` 定义在 `backtrader/lineroot.py:120`（`setminperiod` 中 `if getattr(self, "_ltype", None) == LineRoot.StratType: self._user_minperiod = max(1, int(minperiod))`），`strategy.py` 仅在 `1175` 读取；`_resolved_secondary_clock` 声明在 `backtrader/linebuffer.py:76`，`strategy.py` 在 `1041` 写、`1437` 读，`indicator.py:399` 使用。R2 的改动清单应据此修正。

### MED-03 §2 诊断措辞「共800个不同 Order」与 §9.3 自相矛盾

实测（Q=200，`exactbars=0/1` 各一次）：`broker.orders` = 200（distinct ref = 200），`strat._orders` = 600（distinct ref = 200），并集对象 id = **800**。即 800 是**不同 Order 对象数**，`order.ref` 只有 200 个。§9.3 已正确要求「独立计数原单和各通知副本，不只数 `order.ref`」。§2 的「共800个不同 Order」应改为「200 个 `order.ref` / 800 个 Order 对象」。另建议在诊断中补 `_fee_corrections_applied`（实测为 0/空），因为它是 §6.4.3 清理清单的第二项。

### MED-04 §3.2 互斥清单措辞与真实描述符不符

§3.2 写「cheat-on-open/close」。实际描述符为 `cheat_on_open` 与 `broker_coo`（19 个描述符中），**不存在** `cheat_on_close`。R0 的能力矩阵应按真实描述符名书写。

### MED-05 `TradingCalendarBase` 不具备夜盘语义，不能作为 §5.2 的备选

§5.2 第 1 条写「可对接仓库既有 `TradingCalendarBase` 或 `backtrader.futures.calendar.ExchangeSessionCalendar` 的显式会话/交易日语义」。

实测：`TradingCalendarBase`（`tradingcal.py:54`）只有 `open/close/holidays/earlydays/offdays` 参数与 `nextday`/`nextday_week`/`last_weekday`/`last_monthday`/`last_yearday` 等能力，**无夜盘/交易日语义**。夜盘语义只在 `futures/calendar.py` 的 `SessionWindow`（233-272，China UTC+08:00 墙钟、`session_date` 显式、"a night segment can be labeled with its actual ActionDay while belonging to the following TradingDay"，并校验窗口 ≤24h、最多跨一次午夜）与 `ExchangeSessionCalendar`（309，frozen dataclass，含 `trading_days`/`product_universe`/`product_days`/`sources`/`complete`/`evidence_mode`）。

**修正要求**：§5.2 删掉「或 `TradingCalendarBase`」；并说明 B2 合成日历若要复用 `ExchangeSessionCalendar`，必须显式标注 `evidence_mode`（如 `expected_rule_derived`）与 `complete`，不得冒充交易所真实日历（计划 §9.1 B2 已声明「这是合成日历，不冒充交易所十年真实数据」，需与该 dataclass 的 `sources`/`evidence_mode` 合同对齐）。

### MED-06 §6.1 `DynamicIndicatorScope` 需自备的协议面被低估

计划给出的「最小 `LineIterator` owner 协议」为 `addindicator`、`_lineiterators`、`_clock = dynamic_data`、`datas = [dynamic_data]`。实测框架要求更宽：

- `addindicator` 是硬性要求（`lineiterator.py:880`、`907` 会校验 `hasattr(owner, "addindicator")`，否则 owner 被置 `None`）；`OwnerContext.set_owner` 确实存在（`backtrader/metabase.py:104`，`@staticmethod @contextmanager`，底层 `threading.local()` @62），计划这一引用**正确**。
- 推进路径上会被直接下标访问：`_lineiterators`（`lineiterator.py:1604` `_stage2`、`1863` `_once`、`1997` `_next`、`2199` `qbuffer`）；`datas`（`_clk_update` 1800、`qbuffer` 2203）；`_clock`（`_clk_update` 1816 调 `len(self._clock)`，`_once` 1854 调 `self._clock.buflen()`）。
- 还需：`_ltype`（`1006`）、`_minperiod`（单数；`_minperiods` 复数**只存在于 Strategy**）、`_lineaction_datas`（`1236`，`_next` 1958 读取）、`_stage2`（`lineroot.py:84`/`636`，`lineiterator.py:1571` 递归 `datas` + `_lineiterators.values()`）、类属性 `_nextforce`/`_mindatas`（`1004-1005`）、`plotinfo`/`plotlines`（`1086`/`1089`）。
- **注意**：`_oncepost` 不在 `LineIterator` 上，只在 `Strategy`（`strategy.py:1417`）；`_addindicator` 也不在 `LineIterator`，只在 `Strategy`（`1237`）；`_getlinealias` 是 `LineSeries` 的 classmethod（`lineseries.py:914`）。

另：`Strategy._periodset`（`strategy.py:846-1013`）用 `iter_indicator_tree` BFS 遍历 `self._lineiterators[IndType]`（`854-870`），并用 `_feed_of()` 经 `_clock`/`datas`/`_owner`/`_owner_ref` 反查每个节点跟随的 feed。动态指标不入 Strategy 树意味着作用域必须自备 `_periodset` 等价实现、`qbuffer` 递归与 `_stage2` 递归；**并且**当动态指标依赖 `self.underlying_sma`（在 Strategy 树内）时，作用域的 `_stage2` 递归（`lineiterator.py:1571`）可能重复 `_stage2` 固定标的——需要显式去重。

**修正要求**：R0 把 `DynamicIndicatorScope` 的协议面列为完整清单（含上列成员），并明确跨 owner 依赖的 `_stage2`/`qbuffer` 去重规则与「不得重复推进固定标的」的断言（AC52-10 已要求「不重复推进」，需写明实现机制）。

### MED-07 §9.3 两处「合计 ≤8,192 条或 32 MiB」预算口径重叠，且缺总账

§9.3 表格中：

- 「写入批次…待写/未确认值记录**合计**最多 8,192 条或 32 MiB，二者同时约束」
- 「执行片段与 TradeHistory…未消费/未确认明细总数**合计** ≤8,192 条且 ≤32 MiB」

两行都写「合计」。若指同一集合则重复计数；若是两个独立配额，则未确认内存上限实际为 64 MiB，且与「SQLite 页缓存 ≤64 MiB」「Python 查询缓存 ≤32 MiB」的关系没有总账。

**修正要求**：R0 给出**一张总预算表**——未确认记录（写入队列）/ `_BoundedExBitRing` / `Trade.history` / SQLite 页缓存 / Python 查询缓存 / SQLite 连接 / 对象容器 / 目录与事件索引，各自条数与字节上限，以及它们之和相对 2 GiB RSS 门槛的余量。

### MED-08 §4.1 目录 128 MiB 预算的主要占用者是事件索引而非目录行

按 100,000 合约估算：`__slots__` 行对象（~20 槽）约 200 B → 约 20 MB；唯一 `instrument_id` 字符串约 70 B → 约 7 MB；排序事件队列 100,000 × 3~4 事件 × 约 130 B → 约 40–52 MB；期权链桶索引约 1–4 MB。合计约 **70–85 MB**——可行，但余量不大，且**事件队列是最大单项**。

计划把预算写成「目录与静态事件索引常驻内存须 ≤128 MiB」是对的（已包含索引），但应要求 R0 给出**逐字段/逐结构字节预算**并实测（§9.2 已要求「单独在启动完成、进入首根 bar 前采样报告」，需补分项）。

**修正要求**：明确「预排序游标 vs 最小堆」的取舍——若用磁盘预排序游标，事件队列内存可显著下降，但 §4.1 的「活跃桶索引」必须留在内存；两条路线各自的分项预算都要写。

### MED-09 封存壳协议与「严禁篡改共享 `OrderParams`」的边界需写成前置不变式

§6.3 第一层要求封存时「断开 `_env`（指向 `Cerebro`）、`_feed`、`_store`、`_filters`、`notifs` 及动态指标作用域引用」；§6.4.3 严禁「直接篡改 `order.p.data = None`、`order.owner = None` 或原地清空仍被未消费浅拷贝共享的 `p/created/exbits`」。

实测：`order.__getattr__`（`order.py:543-559`）把 `data`/`owner` 代理到 `p`；`Order.clone()`（`order.py:726-737`）是 `copy(self)` + `obj.executed = self.executed.clone()`，因此原单与所有通知副本**共享同一个 `p` 对象**（实测 `b.orders[0].p is strat._orders[0].p` 为 True）；`OrderData.clone()`（`order.py:406-414`）先**原地修改原对象**的 `p1/p2`（`markpending()`），再 `copy(self)`，`exbits` 仍是同一个 deque。

因此封存只能修改 **Data 实例自身**的属性，不得触碰任何 `OrderParams`。

**修正要求**：把「封存不得修改任何 `OrderParams`/`OrderData`」写成第一层封存协议的**前置不变式**；并补一条检查——封存后 `order.data` 仍返回同一 `id(data)`，但任何行情读取（`close[0]`/`datetime[0]`/`array`）抛 `ArchivedDataAccessError`。§6.3 已隐含此意（「保持该 `Data` 实例的 Python 对象身份（`id(data)`）不变」），但未写成不变式。

### MED-10 §4.2 示例本身落在被禁用的短路配置上

§4.2 示例为 `bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)` + 单个 `adddata(underlying_feed)` + `add_dynamic_universe(...)`。§2 表已正确识别「单固定标的 + 动态宇宙是标准用法；启用动态模式或 `history_policy` 时必须显式关闭该短路快路径」。

实测确认该配置**会**触发短路，且两个开关都不在守卫里：

- `runnext.py:686-701` 的短路守卫包含 `single_data`、`not has_qcheck`、`single_default_haslivedata`、`default_broker_notifications`、`default_backbroker_next`、`single_default_datanotify`、`not has_timers`、`not has_timerscheat`、`not cheat_on_open`、`not has_stores`、`not has_runwriters`、`not broker_userhist`、`not broker_fundhist`——**不含 `exactbars`、不含 `stdstats`**。
- `strategy.py:2018-2027` 的 `_fast_simple_next` 恰好要求 `not self._has_analyzers and not self._has_observers`——即 `stdstats=False` 正是**开启**条件。

短路体（`runnext.py:721-771`）还会跳过 `self._brokernotify()`、`self._next_writers()`、`self._storenotify()`，并在 `strat_orderspending/tradespending` 为空时**内联** `next/nextstart/prenext`（因此无 analyzer/observer 更新）——受管 6 阶段在该循环体内**没有任何插入点**。

**修正要求**：§4.2 示例与 AC52-01 的「单固定标的+动态模式不误走短路」应合并为**同一条可执行样例**；并要求 R2 提供一个**可断言的证据**（例如受管阶段计数器 / 短路标志）证明走的是正常循环，而不是仅靠配置推断。

### MED-11 Observer 合同应点名具体类，而非泛指「未适配 Observer」

§3.1 的 Observer 合同泛指「依赖全量动态成员宽表、固定 `dataN` 映射或无界缓存事件明细的 Observer」。实测应点名的具体类：

- `backtrader/observers/trades.py`：`Trades`（32，lines `pnlplus/pnlminus`，`params={"pnlcomm": True}`）、`DataTrades`（140）——`DataTrades` 声明 `data0..data9`（161）并通过 `_expand_lines_for_feeds`（212，调用点 193）按 feed 数动态扩展实例 `Lines` 容器；docstring 明确「A custom subclass that overrides `lines` with a fixed smaller capacity still fails closed during construction」。在动态模式下若被挂载，会尝试为动态合约扩展列。
- `_cerebro/execution.py:508-520` 的默认挂载：`observers.Broker`、`observers.BuySell`（`oldbuysell` → `barplot=False`，否则 `barplot=True`）、`observers.Trades`（当 `oldtrades` 或 `len(self.datas)==1`）否则 `observers.DataTrades`。
- `observers/trade_logger.py`（见 HIGH-01）。

**修正要求**：§3.1 与 AC52-01/AC52-17 显式点名 `Broker` / `BuySell(multi=True)` / `Trades` / `DataTrades` / `TradeLogger` 五个类的支持/拒绝结论与所需有界参数。

---

## 4. 低危问题（LOW）

### LOW-01 §10 打包表述过严且未点出真实风险

§10 写「确保新增子包纳入 `setup.py` / `pyproject.toml` 打包清单」。实测 `setup.py:17-33` 用 `find_packages(exclude=[...])`，`pyproject.toml:45-46` 用 `[tool.setuptools.packages.find] include = ["backtrader", "backtrader.*"]`——两者均为通配发现，新增 `backtrader/data_lifecycle/`、`backtrader/history_archive/` 只要含 `__init__.py` **无需手工登记**。真正需要手工登记的是 `package_data`（`setup.py:37-41`、`pyproject.toml:48-49` 显式白名单）——新增子包内的非 `.py` 数据文件（例如 schema SQL、fixture）需另行声明。

### LOW-02 §8.1 的「测试专用内存对照 sink」与 §6.4.2「不同时建设多套历史后端」需划清边界

§8.1 写「测试专用的有界小样本内存对照 sink vs 生产 SQLite 持久 sink」；§6.4.2 写「也不同时建设多套历史后端」。需明确：内存对照 sink 是**测试 fixture 内的对照实现**，不进入 `backtrader/history_archive/` 的公开 API，也不作为产品代码的第二套后端。

### LOW-03 §6.4.2 数值存储口径含糊

「数值按 IEEE 754 `float64` 精确可逆表示（如 SQLite `REAL` 配合必要的 `float.hex()` / 精确整型最小单位校验）」——SQLite `REAL` 本身是 IEEE 754 double，可精确往返；`float.hex()` 存 TEXT 是另一种选择。二者应二选一或明确分工（建议：金额用整型最小单位，价格/数量用 `REAL` 并在 schema 注释声明），否则实现者可能同时写两份。

### LOW-04 §9.2 的 B1 比值阈值应标注为噪声容差而非性能目标

§9.1 B1 场景下只有 1,000 个合约活动，其余目录项不活动；§9.2 又要求「逐事件全目录扫描与历史零持仓全扫描计数必须为零」。若计数确实为零，稳态单步比值理论上应 ≈1.00，`≤1.20`（中位数）/ `≤1.25`（p95）偏松。建议明确标注为「噪声容差上限」而非「允许 20% 退化」，避免被误读。

### LOW-05 §9.2/§9.3 的 2 GiB RSS 门槛缺分项预算

`≤2 GiB` 与目录 128 MiB、SQLite 64 MiB、查询缓存 32 MiB、未确认记录 32–64 MiB 相比余量很大；真正风险在 1,000 并发 Feed 的 7 线 × 64 格窗口（约 3.6 MB，很小）、目录与事件索引（128 MiB）、以及**输出/归档缓冲与解释器基线**。计划应给出 RSS 分项预算，否则「无未解释持续增长」（§9.2）难以判定。

### LOW-06 AC52-34 同时出现在 R4 与 R5，需标注分段

R4 退出条件写「AC52-34 的小样本回收与兼容前置检查通过」，R5 写「AC52-22–24、26、33、34 全部实测达标」。这是有意的分段，但 §8 表中 AC52-34 只有一行且未标注「R4 部分 / R5 完整」，容易在验收记录中只记一次。建议在 §8 表的「本次状态」列或 §7 表中标注分段。

---

## 5. 经核实成立、应予保留的部分

以下断言已实测确认成立，评审不要求修改（列出以示已核对）：

**门禁与兼容**
- `vars(bt.Cerebro)` 恰好 **19** 个 `ParameterDescriptor`（实测逐个列出：`preload/runonce/maxcpus/stdstats/oldbuysell/oldtrades/lookahead/exactbars/optdatas/optreturn/objcache/live/writer/tradehistory/oldsync/tz/cheat_on_open/broker_coo/quicknotify`）；`test_cerebro_iter28_compatibility.py:110-111` 断言 `len == 19` 且与 baseline 字典全等；`cerebro_star` 由 `scripts/iter28_m0_exports.py:17-20` 以 `exec("from backtrader.cerebro import *")` 的非下划线名排序得到，`cerebro.py` **无 `__all__`**。因此「不在 `Cerebro` 上新增描述符」+「新增模块导入一律 `_` 前缀私有别名」两条要求**正确且必要**。
- `exactbars` 非 0 时强制 `_dorunonce=False`、`_dopreload = _dopreload and _exactbars < 1`（`cerebro.py:788-792`），与计划示例 `exactbars=1` 一致。
- 打包通配发现、`black line-length=100`（`pyproject.toml:51-52`）、`mypy` 配置（`71-90`）、`py.typed` 存在且已声明、`.pylintrc`、`Makefile` 的 `BT_CONDA_PYTHON`（`Makefile:5`，默认值与 §10 一致）均核对无误。

**引擎与数据源**
- `_prepare_run`（`_cerebro/execution.py:338`）先遍历 `self.feeds` 做 `feed.start()`（365-367），再在 `not predata` 分支遍历 `self.datas` 做 `reset()`/`extend()`/`_start()`/`preload()`（382-390）——「延迟的是完整初始化和行情读取，不只是用户循环」成立。
- `feed.py:923-1024`：`load()` 在 `973` 调 `self._load()` 取得 bar，`1016`/`1021` 才做 `fromdate`/`todate` 边界判断；`CSVDataBase.start`（`1343-1360`）在 `1357` `open(self.p.dataname)` 并 `1360` `readline()` 跳表头——「时间过滤不能代替合约激活管理」成立。
- `runnext.py:460-464` 与 `runonce.py:79-80` 均建局部 `datas` 列表；runnext 主循环 `for data in datas`（1311）、`for data in datas1`（1320）、`[data.next(ticks=False) for data in datas]`（1021）——「必须改变实际调度范围，不能只修改 Strategy 列表」成立。
- `add_live_bar_cohort`（`cerebro.py:553`）、`_live_bar_cohort`（497-501 / 599-601）、`_use_event_feed_run`（813，为真时强制 `_dorunonce=False`、`_dopreload=False`）、`account_book`（`backtrader/account_book.py:71 bind_account_book` / `96 unbind_account_book` / `56 is_unavailable_account_book`，消费侧 `strategy.py:4785`）均存在，互斥清单可执行。

**指标与依赖**
- `addbinding` 在被依赖方登记并顺带 `binding.updateminperiod(self._minperiod)`（`linebuffer.py:1114-1124`）；`bindings` 是普通 list（340）；**无解绑 API**；`minbuffer` 单调不减且会 `reset()`（586-605）；`LineBuffer.qbuffer`（559-574）用行自身 `_minperiod` 设 `maxlen`，`savemem` 在 LineBuffer 层未被使用；`LineActions.qbuffer`（1904-1910）强制 `super().qbuffer(savemem=1)`；`LineIterator.qbuffer`（2180-2204）在 `savemem=0` 时跳过 `line.qbuffer` 但仍递归子指标。
- `test_qbuffer_minbuffer_retention.py:203-210` 断言每条 line `maxlen >= 2`（即计划所述「至少保留 2 格」），配套断言 `minbuffer` 不得切模式/不得动 `_minperiod`（190-200）、`line_minperiods` 与 baseline 一致（222-226）。计划引用准确。
- `Strategy._lineiterators` 为 `{IndType: [], ObsType: [], StratType: []}`（`strategy.py:2713-2717`）；`Strategy._stage2`（800-806）；`getdatabyname` 走 `self.env.datasbyname[name]`（3848-3857，dict 查找，非线性扫描）——「已知固定合约查询无须线性扫描」成立。
- `OwnerContext`（`metabase.py:65`）与 `set_owner`（`104`）确实存在，计划 §6.1 的引用正确。

**Broker / Order / Trade**
- `Order.__getattr__`（`order.py:543-559`）代理 `data`/`owner` 到 `p`；`Order.clone()`（726-737）浅拷贝 + 仅替换 `executed`；`OrderData.clone()`（406-414）先原地 `markpending()` 再 `copy`；`exbits` 为 `collections.deque`（259-260），`p1/p2` 为**相对 deque 的切片下标**（`iterpending()` = `islice(self.exbits, p1, p2)` @388-394；`markpending()` = `p1, p2 = p2, len(self.exbits)` @397-403）。计划 §6.4.3 提议改为「绝对序号 + `base_offset` 滑窗」是必要的（否则 `popleft()` 后 `p1/p2` 立即错位）。
- `BackBroker`：`orders=[]`（434，注释 `# will only be appending`）、`submitted`/`notifs`/`_toactivate`/`pending` 为 deque、`_ocol=defaultdict(list)`、`_ocos={}`、`_pchildren=defaultdict(deque)`；`orders` 只 append（1375）无删除；`_ocos` 只含整数 ref→ref（1506-1513），`_ococheck`（1479-1497）只 `self._ocol.pop(ocoref, None)`，**从不删除 `_ocos` 键**（全仓无 `del self._ocos` / `_ocos.pop`）——计划「`_ocos` 数字映射也会累计」成立。
- 持仓存储：`positions`/`long_positions`/`short_positions` 为 `defaultdict(Position)`、`d_credit = defaultdict(float)`，键为 **Data 对象**（`_position_storage_key` @643-645）；`comminfo` 按名称登记（`broker.py:88-100`、`265-278`、`327`、`338`）。`_get_value`（`bbroker.py:1134-1183`）在 `datas is None` 时先 `for pos in positions.values()`（1158），`_get_value_net` 再 `for data in datas or positions:`（1085）遍历全部键；`next()` 另有 `for data, pos in self.positions.items():`（2569）——**确为 O(历史合约键数)**，计划 §6.2 的活跃非零持仓集合与零仓键清理要求成立且必要。
- `TradeHistory`（`trade.py:33-34`，`AutoOrderedDict`）的 `doupdate`（106-114）直接 `self.event.order = order`；`Trade.history = []`（268）在 `update`（462-476）无条件 append，**无上界无清理**——计划成立。
- `Strategy` 容器：`_orders=[]`、`_orderspending=[]`、`_trades=collections.defaultdict(AutoDictList)`、`_tradespending=[]`（349-352）；`clear()`（2244-2251）只搬 `_orderspending` → `_orders` 并清 `_tradespending`，**不触碰 `_fee_correction_trades` / `_fee_corrections_applied`，也不清 `_orders`**；`_addnotification`（3082-3099）非 simulated 时 append `_orderspending` + `_apply_fee_corrections`。
- `OptionPremiumCommInfo`（`commissions/option_premium.py:158`）docstring 明确「Premium option accounting over neutral, source-bound SDK rule facts…Seller margin remains unavailable until a neutral pre-fee margin fact can be consumed without double counting」；`getpremiumvalue`（467-480）= `quantity * price_value * mult`；`BackBroker` 两处拒绝（`1763-1771` 净仓 `_execute`、`1988-1996` 双向 `_execute_dual`）——计划「绝不放宽 `OptionPremiumCommInfo` 的既有安全约束」边界正确。另有非拒绝用途的 `getpremiumvalue` 探测（1782-1785、2002-2005，走 `getoperationcost(..., role="close")`），计划 §6.2 提议的 `BacktestOptionCommInfo` 需注意**不要**意外命中这两条 `role="close"` 分支的语义差异。
- `Order.Close`：`_try_exec_close`（`bbroker.py:2144-2173`）仅在 `dt0 > order.created.dt` 且 `dt0 >= order.dteos` 时执行；`pannotated is not None and dt0 > order.dteos` → `ago=-1`/`execprice=pannotated`，否则 `ago=0`/`execprice=pclose`；否则只 `order.pannotated = pclose`。`dteos` 来自 `order.py:705-723`（`data.p.sessionend` 推导，与合约生命周期无关；`simulated` 时为 `0.0`）。`bbroker.py:2155` 有一行被注释掉的 `# or (self.get_param('eosbar') and dt0 == order.dteos):`。**全仓 grep `last_trade_at` 零命中**——计划 §5.2 第 3 条关于「最后一根可交易 bar 上的 `Order.Close` 合同」与「跨越 `last_trade_at` 的未完成挂单收尾合同」是**真缺口**。
- `CsvSink`（`research/sink.py:242-260`）继承 `MemorySink`（68-82），`on_point`（105）逐点 append，`finalize`（250-253）一次性 `to_csv`——「不能用现有 `research.CsvSink` 的完整内存收集冒充流式落盘」成立。
- Analyzer（`analyzer.py:135-159`）在 `__init__` 一次性快照 `strategy.datas` 并生成 `data`/`data_%s`/`data_%d`/`data%d`/`data%d_%s`/`data%d_%d` 别名，之后不再随策略变化——「Analyzer 初始化时绑定固定数据别名」成立。

**基准算术（已实算）**
- B2 日历：2016-01-04 至 2025-12-31 的周一至周五 session 数 = **2608**（与计划一致）。2500 session × 40 = 100,000 合约；100,000 × 25 = 2,500,000 合约 bar；40/日 × 25 日 = 1,000 峰值并发存续；第 2,500 个 session 上市的最后一批需 session 2500–2524（共 25 根）→ 2,524 ✓；剩余 2,608 − 2,524 = 84 个 session 用于验证空活动集合。
- B3：16 日 × 200 = 3,200 合约；3,200 × 5 日 × 240 = 3,840,000 合约 bar；200/日 × 5 日 = 1,000 峰值并发 ✓。
- B4：Q 单 → Q 次成交、3Q 条 `Submitted/Accepted/Completed` 通知、Q/2 个闭合 Trade ✓（实测 Q=200 → 200 原单 / 600 通知 / 800 对象 / **100 闭合 Trade**）。
- B5：2 × 100,000 单位 × 1 单位/bar = 200,000 执行片段，1 个闭合 Trade；200,004 根 bar ✓。`backtrader/fillers.py` 只有 `FixedSize`(22) / `FixedBarPerc`(58) / `BarPointPerc`(92)；`FixedSize.__call__` 返回 `min(order.data.volume[ago], abs(order.executed.remsize), size)`，配合「每 bar volume≥1」可得到每 bar 1 单位——计划「用确定的 filler」可行，应直接写为 `bt.fillers.FixedSize(size=1)` 并冻结。
- B6：10,000 组 × 3 单 + 10,000 组 × 2 单 = 50,000 订单 ✓。
- `PRAGMA cache_size=-65536` = 65536 KiB = **64 MiB** ✓。
- 1,024 条 / 4 MiB 批次与 8,192 条 / 32 MiB 的一致性（8,192 × 4 KiB = 32 MiB）✓（但见 MED-07 口径重叠）。
- 基线诊断可复现（Q=200，202 根 bar，alternating buy/sell 1 单位）：`broker.orders`=200、`strat._orders`=600、并集对象 id=800、`_fee_correction_trades`=200、`exactbars=0/1` 结果一致、`order.data is feed`=True、`order.owner is strat`=True、原单与通知副本共享同一 `p` 对象=True。

---

## 6. 建议的 R0 冻结清单补充

在计划现有 R0 退出条件基础上，建议追加以下可执行项：

1. **冻结 B4/B5/B6 的完整 `setcommission(...)` 参数串**（含 `commtype` / `percabs` / `stocklike` / `mult`）与 B5 的 `bt.fillers.FixedSize(size=1)`，并把预期账本改为与实测口径一致（BLOCK-04）。
2. **冻结归档检查点位置**：`Strategy.clear()` 之后；并规定归档模式下 `clear()` 不得重新 append 已归档通知（BLOCK-02）。
3. **冻结 `_fee_correction_trades` / `_fee_corrections_applied` 的可清理判据**（BLOCK-03）。
4. **冻结共享固定标的窗口预声明规则**：运行期禁止对共享固定标的产生任何 `minbuffer` 增长；超窗 → 构建期拒绝（BLOCK-01）。
5. **冻结 `bindings` 策略**（禁止 or 记录移除，二选一）+ 移除实现约束 + 归档后计数为零的断言（HIGH-03）。
6. **冻结受管 6 阶段的具体挂载点**，并声明阶段 2/3 相对现状为重排、给出等价性论证要点（HIGH-04）。
7. **冻结跨源动态指标的 `_clock` 归属规则**与「固定标的有新 bar 但动态合约无新 bar」时的推进规则（HIGH-05）。
8. **冻结 `DynamicIndicatorScope` 的完整协议面**（MED-06 清单）与跨 owner `_stage2`/`qbuffer` 去重规则。
9. **补齐 R2/R3 改动位置**：`_cerebro/registry.py`、`_cerebro/lifecycle.py`（HIGH-06）；并冻结 `_cerebro/runnext.py` 行数上限（HIGH-07）。
10. **补齐 §9.3 总预算表**（MED-07）与 §9.2 RSS 分项预算（LOW-05）。
11. **给出 §4.1 目录/事件索引的逐结构字节预算**并实测（MED-08）。
12. **点名 Observer 支持清单的五个具体类**（MED-11）与 TradeLogger 的三个有界参数（HIGH-01）。
13. **修正全部行号引用为符号名锚点**，并把基线 commit 更新为 `301da2d53`（HIGH-01、HIGH-02）。
14. **§5.2 删掉 `TradingCalendarBase` 作为夜盘备选**；说明 B2 合成日历与 `ExchangeSessionCalendar` 的 `sources`/`evidence_mode`/`complete` 合同对齐（MED-05）。
15. **§8 标注 AC52-34 的 R4/R5 分段**（LOW-06）。

---

## 7. 本次评审实际执行的验证

**直接执行的命令/脚本（只读，未修改仓库任何文件；临时脚本写在 `/tmp/iter52probe/`）**

| 项 | 方法 | 结果 |
|---|---|---|
| 当前 HEAD 与工作区 | `git log --oneline -8`、`git rev-parse HEAD`、`git status --porcelain` | `HEAD = 301da2d53`；计划文件为 modified |
| 19 个 `ParameterDescriptor` | 反射 `vars(bt.Cerebro)` 过滤 `ParameterDescriptor` | 恰好 19 个，名称与类型已列出 |
| `cerebro_star` 计算方式 | 读 `scripts/iter28_m0_exports.py:17-20` | `exec("from backtrader.cerebro import *")` 非下划线名；`cerebro.py` 无 `__all__` |
| B2 session 数 | Python 逐日累加 2016-01-04..2025-12-31 的 weekday | 2608 |
| 基线诊断（Q=200） | 自建 202 bar PandasData + 交替 buy/sell 1 单位，`exactbars=0/1` 各一次 | 200 / 600 / 800 对象、100 闭合 Trade、`_fee_correction_trades`=200、`_fee_corrections_applied`=0 |
| 佣金口径 | `setcommission(commission=0.01, mult=1, stocklike=True)` 后读 `comminfo` 参数与 `getcommission(1,100)` | `commtype=COMM_PERC`、`percabs=True`、每笔 **1.0** |
| 通知与 `next` 的相对顺序 | 12 bar 探针，记录 `notify_order`/`notify_trade`/`next` 事件序 | 通知在同 bar 的 `next()` 之前投递 |
| 原单与副本共享 `p` | `b.orders[0].p is strat._orders[0].p` | True |

**委派子代理完成的只读核查（3 个 Explore 代理）**

1. Broker / Order / Trade / Strategy 引用链（8 项）；
2. Cerebro / 引擎 / 数据源 / 日历 / Observer / Analyzer（10 项）；
3. 指标 owner 协议 / `addbinding` / `minbuffer` / `qbuffer` / 打包 / 质量门禁 / Makefile（10 项）。

**未执行 / 局限**

- 未运行 `make test-strategies`、`make test-fast` 或任何 pytest 套件；本评审不引用任何测试通过/失败结论。
- 未运行 B0–B6 任何规模基准；计划中所有规模门槛仍为 `NOT_RUN`，本评审不改变该状态。
- 未验证 wheel 仓外安装（AC52-25）。
- 未读取任何其他评审文档（按要求）。
- 计划 §2 提到的「单独保留一张终态订单也能通过 `owner/data` 引用保留该小样本的 Strategy、Cerebro 和行情源」只做了引用链确认（`order.data is feed`、`order.owner is strat`），未做完整可达性/回收实验；该实验应由 R0 基线单测承担。
