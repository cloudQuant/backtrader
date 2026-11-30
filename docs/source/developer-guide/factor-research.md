# 原生 Indicator 因子研究

迭代45把因子计算留在 Backtrader，把标签、IC、多因子合成与报告放在 fincore。所有研究因子继承 `FactorIndicator`；`FactorStrategy` 负责装配和采集，作者不用为每个因子重写策略的 `next()`。

重构与性能验收见[45–46优化验收结果](../../_internal/opts/requirements/迭代45-46优化/验收结果.md)。迭代47增加公式式 build，48补齐全部101式。当前接口将build合并到原因子类，模式在绑定时选择；本轮实施和验收状态见[单类双模式重构](../../_internal/opts/requirements/迭代49-因子单类双模式重构/实施与验收.md)。[48验收结果](../../_internal/opts/requirements/迭代48-Alpha101-build实现/验收结果.md)保留旧双类版本的证据。

> 迭代45-46优化（2026-10-22）后，研究链路直接产出普通 `FactorPanel`：`ResearchDataset`、`inputs.py`、`dataset.py`、`storage.py`、`field_validation.py`、PIT/as-of 表、`table:` 绑定和 `classification_bindings` 已删除。本文描述的是当前 API；历史快照文件不再保证可读。

迭代47的四公式build、三个500资产示例完整配对和固定wheel验收已通过，见[47验收结果](../../_internal/opts/requirements/迭代47-因子build简洁模式与算子增强/验收结果.md)。48另验收全101式T320/T640/T1280四路矩阵、12张下游评价表、101对实际报告及新wheel的149项检查。固定fixture中的不可计算指标保留原因与PARTIAL状态，不把两实现一致解释为所有因子都有可用IC。

当前单类版本已通过725项源码单测、全101三种历史长度四路矩阵、完整下游报告比较，以及固定提交`166a644a`的159项安装测试和三个实际示例配对。范围、版本和证据见[49验收记录](../../_internal/opts/requirements/迭代49-因子单类双模式重构/实施与验收.md)。

## 环境与职责

研究入口要求 Python 3.11+ 及 pandas，普通 Backtrader 核心同样要求 Python 3.11+；采集和 CSV 交换不需要 fincore。只有评价时才加载包含本轮研究 API 的 fincore 安装产物，不能用同版本号的旧包替代。

- `FactorIndicator`：原生参数、输入、子指标、逐资产输出线和计算过程。
- `ResearchSpec` / `FactorSpec`：日历、研究窗口、目标资产、分组、因子参数及字段绑定。
- `FactorStrategy`：原生指标装配、同步网格采集，把结果写入 `FactorSink`；不提交或撤销订单。
- `FactorPanel`：五类普通帧（factors/grid/prices/universe/groups）加窗口、顺序和方向声明；不是不可变快照，也没有数据身份。
- `MemorySink` / `CsvSink`：采集出口。默认内存面板；`CsvSink` 在结束时写出六个 CSV。
- fincore：未来收益标签、方向和截面变换、固定权重组合、IC/Rank IC/ICIR、分层、覆盖率、分位换手、因子相关性和导出（含 `turnover` 表）。

`ResearchSpec.snapshot_id` 只是调用者的数据版本声明，不校验或生成面板身份；需要将声明用于评价时，须在 `ResearchEvaluationSpec` 中显式传入。

研究异常统一定义在 `backtrader.errors`，直接导入使用 `from backtrader.errors import ResearchError, ResearchConfigError`。`ResearchConfigError` 同时保留 `ValueError` 捕获行为；`backtrader.research.ConfigError` 是同一对象别名。

普通 `bt.Strategy` 的 cohort 实时因子用法与研究入口不同，见[实时因子指南](factor-live.md)；实时 API 的安装和真实 SimNow 验收仍在进行。

## 写一个因子

原生写法保留 `__init__`、`super()`、`self.p`、`self.datas` 和 `next()`。每个资产的输出是独立的 Backtrader 数值线，不能把整个截面的字典写进一条 float line。

```python
import math
import backtrader as bt
from backtrader.research import FactorIndicator


class CloseMAFactor(FactorIndicator):
    lines = ("factor",)
    params = (("period", 20),)
    formula_fields = ("close",)

    @classmethod
    def lookback_h(cls, period=20):
        return period - 1

    def __init__(self):
        super().__init__()
        self.averages = {
            data: bt.ind.SMA(self.field("close", data), period=self.p.period)
            for data in self.target_datas
        }

    def next(self):
        for data in self.target_datas:
            value = float("nan")
            if len(data) >= self.p.period:
                close, average = self.field("close", data)[0], self.averages[data][0]
                if math.isfinite(close) and math.isfinite(average) and average != 0:
                    value = close / average
            self.outputs[data].factor[0] = value
```

`lookback_h` 表示当前格点之前需要的历史格数，20格均线为19。它不是“已经有足够有效数据”的保证：中间缺格仍会使该格点及其后 `lookback_h` 个格点的因子值记为 NaN。新增因子需要独立已知答案验证其 H 和真实首个有效时点。

普通 `bt.Indicator` 可以作为因子内部的子指标。配置不接受 `execution`、旧 `line` 或旧 `inputs`。

## 用 build 编写公式

同一个因子类可以只实现原生`__init__/next`、只实现`@classmethod build(cls, ctx, **params)`，或同时实现两者。build返回单个表达式，无需编写资产循环或`next()`。例如只使用build的自定义Alpha003写法：

```python
class MyAlpha003(FactorIndicator):
    lines = ("factor",)
    formula_fields = ("open", "volume")
    lookback_h = 9

    @classmethod
    def build(cls, ctx, **params):
        return ctx.correlation(ctx.rank(ctx.open), ctx.rank(ctx.volume), 10) * -1.0
```

`ctx.open` 等字段必须已声明并显式绑定。表达式支持四则运算、幂、比较、`ctx.where(condition, yes, no)`。条件表达式不能进入 Python 的 `if`、`and`、`or` 或 `bool()`。H仍由类显式声明或按参数计算，不自动推导。

| 用途 | ctx接口 |
| --- | --- |
| 普通指标 | `sma/roc/highest/lowest(value, period)` |
| 逐点数学 | `abs/sign/log(value)`、`signed_power/minimum/maximum(left, right)` |
| Alpha101滚动算子 | `delay/delta/sum/product/stddev/ts_min/ts_max/ts_rank/ts_argmin/ts_argmax/decay_linear(value, period)` |
| 双输入滚动统计 | `correlation/covariance(left, right, period)` |
| 截面运算 | `rank(value)`、`scale(value, a=1.0)`、`indneutralize(value, groups, level=...)` |
| 条件与显式构图 | `logical_or/less_than/equal_to/subtract(left, right)`、`where(condition, yes, no)` |
| 收益率 | `returns()`，依次构造close的Delay(1)、Subtract和Divide |

Alpha101滚动算子沿用`alpha101-v2`的小数窗口取floor规则；普通SMA等接口仍要求正整数周期，两者的缺失值规则也不互换。分类通过同一ctx的字段表达式传入，例如`ctx.indneutralize(ctx.close, ctx.field("industry"), level="industry")`。`less_than`等显式入口可保留常量在左的比较顺序；纯常量减法用`ctx.subtract(1.0, weight)`才能保留实际节点及reason，Python的`1.0 - weight`会提前计算成一个数。

每个绑定后的因子实例只调用一次build。ctx构造普通Indicator/Line依赖，由Cerebro按原有时钟推进；不同研究组和实例不共享节点。build返回后上下文关闭，不能在运行期间继续构图，也不能混用另一实例的表达式。

`ctx.apply(function, *expressions)` 将无状态逐点函数适配为普通子指标，参数仅为当前各输入的float值。025/026的build方法用它保留原生比值与KDJ逐点运算的有限值、除零及严格错误行为；SMA、ROC、Highest和Lowest仍是真实子指标。函数不接收历史数组、整个资产面板或调度权。研究四则算子的DOMAIN_ERROR/NaN语义与任意Python算式并非完全相同，迁移已有因子时应验证极端输入和错误行为。

生产Alpha的101个原类以及025/026的CloseMA、ROC和KDJ.J类均在同一类中提供两种实现：

```python
from backtrader.research import FactorSpec
from backtrader.research.alpha101 import get_alpha

alpha = get_alpha(3)
bindings = {"open": "feed:target:open", "volume": "feed:target:volume"}
native = FactorSpec("native", alpha, "factor", field_bindings=bindings, mode="native")
built = FactorSpec("built", alpha, "factor", field_bindings=bindings, mode="build")
# 已有Strategy中也可直接绑定：alpha.bind(*self.datas, mode="build")
```

`mode=None`按类能力选择：有原生next就使用native，否则使用build；双实现默认native。显式选择未实现的模式会报错。`get_alpha`仅查找类，不再接受mode；旧调用需要迁移到`FactorSpec`或`bind`。mode是独立配置，不能放入公式params；metadata记录解析后的模式，实例的只读`factor_mode`给出实际选择。build绑定跳过作者的原生初始化及计算回调，native绑定不调用build。同一类可在同一策略中使用不同模式，实例参数和子指标彼此隔离。

无需再用`panel_mode`声明选择实现；旧声明不覆盖调用方的mode。build/native与`runonce=True/False`的引擎选择相互独立。当前验收状态见[单类双模式记录](../../_internal/opts/requirements/迭代49-因子单类双模式重构/实施与验收.md)。

025/026 的原生 CloseMA、ROC、KDJ 和普通 RSV 子指标在标准同步 PandasData、完整数组及原始回调条件下，使用 Cerebro 的 `preonce/oncestart/once` 批量计算。数值仍经过普通 line 读写与严格错误检查；build 模式、自定义回调或不支持的 feed/clock 保留逐点回放。这里没有增加调度器。

`lifecycle_diagnostics` 将完整计数与时间样本分开：`call_count/next_count`、`once_range_count` 和 `once_count` 是完整计数；普通离线与 live 实例默认只保留最近 64 个实际 `call_times/next_times` 和 `once_ranges`。`call_times_truncated`、`next_times_truncated`、`once_ranges_truncated` 及 `coverage_times_truncated` 标明对应样本是否不完整。`coverage_times` 默认只是实际逐点调用样本，不包含批量区间的推导时间；不能用它的长度判断整体覆盖。

批量执行只实际记录完成的半开区间 `(start, end)`。默认诊断不把区间展开为观测时间；`once_times` 为空，并在存在批量覆盖时标记为不可用。完整覆盖由逐点调用时对每个 UTC 网格点的真实校验、连续且不重叠的 once 区间校验和相应计数器共同确认：`coverage_count/coverage_matches` 表示两种执行方式的总覆盖，`grid_matches` 只表示逐点调用本身覆盖了整个网格。`expected_call_times_sample` 与 `expected_coverage_times_sample` 是最多 64 项的网格预期样本，来源标记为 `validated_grid_sample`；它们是网格投影，不能当成实际回调观测。

需要完整离线 trace 的受控工具，必须在 `Cerebro.run()` 前进入内部作用域 `_factor_diagnostic_history_capture()`，以便 FactorIndicator 实例构造时保留全量原始调用时间和 once 区间。live 实例即使运行在该作用域内仍保持有界。捕集模式的 `call_times` 是原始逐点观察；`once_times` 以及 `coverage_times` 中由 once 区间展开的部分来自已校验区间对应的网格时间，分别通过 `once_times_source="validated_grid_ranges"` 和 `coverage_times_source="captured_calls_and_validated_ranges"` 明确标记，并非原始时间戳观察。显式捕集会使用无界历史，`lifecycle_capacity_facts` 会报告该存储状态。性能优化的实测进度见[开发与验收记录](../../_internal/opts/requirements/迭代49-因子分析性能优化/开发与验收记录.md)。

一个因子按多个研究组构造实例时，`FactorStrategy.factor_instances[name].lifecycle_diagnostics` 返回按组标记的样本集合，而不是拼成单条完整历史。顶层 `call_times_source="per_group_actual_samples"` 与 `once_ranges_source="per_group_actual_ranges"` 标明字段仍是实际分组样本；相应的 `*_source_by_group` 与 `*_truncated_by_group` 给出每组实际来源及截断状态。顶层 `*_truncated` 在任一组样本被截断时为真，`group_diagnostics` 保留各实例的完整诊断。计数按研究组实例求和：`call_count/next_count`、`once_range_count/once_count`、`coverage_count` 及两个 `expected_*_count` 都是各组之和；`grid_count` 则是共同计算网格长度的最大值，不是组间求和。`grid_matches` 与 `coverage_matches` 要求所有组都匹配。`samples_complete` 只表示五个实际 lifecycle 样本字段（`call_times`、`next_times`、`once_ranges`、`once_times`、`coverage_times`）未被截断；`expected_*_times_sample` 是独立的网格推导样本，不参与此标志。`full_trace_captured` 仅在每组实例都于显式捕集作用域中保留完整历史时为真。检查分组后的原始样本或截断状态时，应使用这些逐组字段；顶层聚合 tuple 本身不代表完整历史。

## 装配研究

`FactorStrategy` 现位于 `backtrader.strategies.factor_strategy`。旧的 `backtrader.research.FactorStrategy` 和 `backtrader.research.factor_strategy` 入口已退役；调用者须更新导入。引用旧模块路径的已保存 pickle 可能无法直接加载，不能假定兼容。迭代 61 的迁移与行为验收状态见其内部计划。

调用方提供完整 UTC 网格。索引名为 `close_time`，另有 UTC `open_time` 列；每行是一根真实闭合 bar。网格必须包含预热、研究窗口，以及最长标签所需尾部。不要通过多个 Feed 日期的交集来生成研究日历。

字段以 `feed:target:<line>` 或 `feed:<name>:<line>` 绑定。对使用 `align_to_grid` 的源，缺失窗口按实际绑定的 Feed 和字段检查；具名源的实际投递时钟若与计算网格不一致，会明确报错，避免读取错位值。不同开盘时间本身不意味着收盘时间不一致。

没有对齐元数据，或元数据未覆盖自定义计算字段时，沿用既有回退，不能据此证明该字段历史窗口完整。手工复制私有对齐元数据到包含研究终点之后尾部的 Feed 不属于受支持接线，应使用 `align_to_grid` 返回的 Feed。元数据也不单独证明被复制或篡改的来源。

```python
import backtrader as bt
from backtrader.research import MemorySink, ResearchSpec, align_to_grid
from backtrader.strategies.factor_strategy import FactorStrategy

research = ResearchSpec(
    grid=grid,
    start=research_start,
    end=research_end,
    targets=("A", "B", "C"),
    source_timezone="Asia/Shanghai",
    calendar_id="declared-session-calendar-v1",
    frequency="1session",
    feed_time_kind="close_time",
    snapshot_id="local-snapshot-v1",
    price_basis="CNY_unadjusted_cash_equity",
)
cerebro = bt.Cerebro(stdstats=False)
for asset, frame in bars.items():
    aligned = align_to_grid(frame, research, asset)
    cerebro.adddata(aligned.feed, name=asset)
cerebro.addstrategy(
    FactorStrategy,
    research=research,
    factors={
        "close_ma": {
            "indicator": CloseMAFactor,
            "params": {"period": 20},
            "panel_line": "factor",
            "field_bindings": {"close": "feed:target:close"},
            "direction": 1,
        }
    },
    sink=MemorySink(),
)
strategy = cerebro.run()[0]
panel = strategy.get_panel()
```

`align_to_grid` 每个资产只做一次 `reindex`：返回截止研究 `end` 的 PandasData feed、计算网格的真实 bar 布尔标记，以及覆盖完整网格（含标签尾段）的 open/close 向量。它不维护 `available_at` 或 PIT as-of 选择。

输入缺格保持 NaN，不前填，也不删除后压缩时间。不同研究组分别进行公式截面计算；额外基准必须显式绑定，不自动变成输出资产。研究只处理同频、闭合的历史 bar，不支持 live、replay、tick 或混合频率。

研究输入使用可检查原始表格的 `PandasData`（或 `align_to_grid` 返回的 feed）。CSV 数据先读为 DataFrame，再明确时间和列映射；直接传入 `GenericCSVData` 会得到 `ResearchConfigError(code='UNSUPPORTED_SOURCE')`。

## 面板、CSV 与复评

`panel.factors` 是 `(time, asset)` 唯一 UTC MultiIndex 的 float64 宽表，只覆盖 `start` 至 `end` 的研究窗口；`panel.grid` 是完整网格，`panel.prices_open/close` 覆盖完整网格（可到标签尾段），`panel.universe` 是研究窗口的布尔宽表，`panel.groups` 是资产到研究分组的映射。

```python
panel.to_csv("research-panel")          # factors/grid/prices_open/prices_close/universe/groups

from backtrader.research import FactorPanel
restored = FactorPanel.from_csv(
    "research-panel",
    start=research.start,
    end=research.end,
    directions={"close_ma": 1},
    target_order=research.targets,
    factor_order=["close_ma"],
)
```

`from_csv` 必须显式获得 start/end、方向、目标顺序和因子顺序；它不从首末非空值推断区间，也不猜 long CSV 的列顺序。缺行、重复键、无穷值和缺文件都会报错；NaN 单元仍有实际行。CSV 是交换格式，没有 manifest、dataset ID 或内容哈希；需要校验的调用方自行计算文件哈希。

## 横截面与多个因子

Alpha003 的计算顺序为：同一时刻对 open 排名、对 volume 排名，然后按资产对两条排名历史做10格相关，最后取负。截面算子的默认成员是“该格点存在真实 bar”的资产；缺 bar 补出的网格行不进入 rank/scale。

同时研究三个因子时，在 `factors` 中配置三个类。它们各自产生原始输出，再由 fincore 按名称、方向、变换及权重组合。不能先对不同量纲的 raw 值直接相加，再把结果当作“各因子排名后的等权合成”。

```python
result = strategy.evaluate(
    periods=(1, 5, 20),
    label="next_open_to_open",
    preprocess="cross_section_rank",
    combinations={"equal_weight": {"close_ma": 1, "roc": 1, "kdj": 1}},
    quantiles=5,
    min_assets=10,
)
result.export("research-report", charts=True)
```

`FactorStrategy.evaluate(...)` 只是 `evaluate_frames(panel, spec)` 的便捷入口。组合成员缺失时不填零、不动态重分权重；显式零权重成员仍是声明的必需成员。

## 标签与结果解释

默认 next-open 标签为 `open[t+1+h] / open[t+1] - 1`，h 是网格 bar 数。h=20 至少需要21根尾部 bar。close-to-close 是统计标签，不表示收盘信号可以在相同收盘价成交。

Pearson IC 衡量数值关系，Rank IC 对两边取秩后衡量排序关系；ICIR 使用有限 IC 序列的样本标准差（ddof=1），不年化。常数、小截面、重复分位边界、零 IC 标准差和缺标签应保留明确原因。

默认损失上限为0.35。分母包含研究窗口内全部 eligible 候选；共同池形成损失也必须计入。重叠的5/20-bar分层收益不直接复利成成交净值。

## Alpha101 的数据边界

`alpha101-v2` 冻结平均秩/n、完整窗口、总体方差/协方差、行业去均值、幂和三值布尔等工程语义。运行时统一 float64：相关/协方差用中心化、缩放和 `math.fsum` 的稳定核；完整常量窗口的协方差和标准差为 0，而常量输入的相关系数为 NaN+DOMAIN_ERROR；单值总体协方差为 0。rank 按实际 float64 精确相等分组，不引入 epsilon。

VWAP 必须是明确来源字段，不能用 OHLC 均价偷偷替代；ADV 的直接字段与显式派生路径互斥。行业/板块/子行业编码是普通 feed 数值线：18 个需要分类的公式把它们声明在 `formula_fields` 中，并要求 `feed:<name>:<line>` 绑定；未知编码为 NaN，不填默认行业。时间变化的编码由调用者逐 grid 预先提供，研究层不维护分类历史。

框架可以处理多种资产，但股票市值和行业字段不适用于所有市场。负价期货、连续合约换月、乘数或资金费相关收益需要有明确定义的预计算标签。公式数值复现不等于复现论文使用的专有数据、收益或交易成本。

正式例子为 `examples/backtest/025_factor_single`、`026_factor_multi` 和 `027_alpha003_panel_acceptance`；三个 quick `run.py` 入口使用 `tests/datas/a_stocks` 的逐股真实日线，默认从 manifest 均匀抽样500只股票，可用 `--max-symbols 0` 使用全部股票，日历取源文件观测到的交易日并集。它们演示 API 和可复现研究，不证明因子具有投资价值。025/026 两个入口先完成原生采集并写出 `factor_values.csv`，可用 `--save-panel` 保存 CSV 面板、`--panel` 跳过 Cerebro 直接复评；只有评价阶段需要含研究 API 的 fincore，该 API 缺失时会跳过评价并以 `PANEL_ONLY` 正常退出。

三个quick入口均可传 `--factor-mode native|build`，优先级为CLI、config.yaml的factor_mode、native默认值。026整体切换三个因子，列顺序仍为close_ma、kdj_j、roc。025/026的 `--panel` 只复评已有面板，不能同时显式传 `--factor-mode`；摘要记录 `factor_mode="NOT_APPLICABLE"`、`factor_calculation="NOT_RUN"`。

027 的 `run_daily.py` 是独立的全市场分块/续跑入口，`--chunk-days` 控制分块；它不使用quick YAML、500只默认值或 `--report` 参数。daily也支持 `--factor-mode native|build`，默认native。模式进入运行指纹并传至实际worker，同一输出目录不能跨模式续跑；为另一模式选择新目录。47的daily验收使用小型多分段真实子进程，不代表5,471只全年验收完成。

需要专业因子图表时，三个 quick `run.py` 入口都支持 `--report`（`--report-language zh|en` 选择默认语言），生成自包含的 `factor_report_<factor>.html`。报告实现位于 fincore 的 `fincore.report.factor.write_factor_report(factor, prices, path, ...)`；Backtrader 的 `write_factor_report(panel, factor_name, path)` 会应用该因子的显式方向，并按 `label` 传入原始价格。默认 `next_open_to_open` 使用开盘价与 `next_open=True`，`close_to_close` 使用收盘价与 `next_open=False`；标签只由 fincore 计算一次。025/026 的报告采用与研究评价相同的配置标签，027 保持默认 next-open。评价和报告不修改传入面板的帧、索引或属性。

Alpha003 的native实现还将rolling correlation与负号乘法组织为两个paired panel：每个物理panel是普通`FactorIndicator`，由Cerebro的Indicator生命周期调度；`pair_panel`为每个目标资产创建轻量逻辑view，共享该物理panel的输出line并选择对应目标。逻辑view不继承Indicator、不注册调度回调。它减少按目标拆分物理算子节点的调度开销，但每个格点仍须计算各目标的结果；固定500测量不能证明全市场超线性成本。当前完整输出verifier通过，性能三对方向改善但波动超过稳定门槛，详见[迭代49 Alpha003配对记录](../../_internal/opts/requirements/迭代49-因子分析性能优化/开发与验收记录.md)。
