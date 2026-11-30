# 可选服务读取代理

> 迭代 77（2026-11-30）：公开代理入口是 `backtrader.ServiceReadProxy`，独立只读 Store 是 `backtrader.stores.ServiceReadOnlyStore`。完整候选验证见迭代 77 实施记录；下方历史记录不代表新候选验收。

`ServiceReadProxy` 将 SDK 账户和行情 facade 投影到框架。`ServiceReadOnlyStore` 管理代理的连接、关闭、历史/实时行情和账户读取，拒绝订单写入以及 live Broker 绑定。它不继承或伪装为 Direct/Gateway Store。

## 装配与读取

部署方先按明确路由构造账户和行情 facade。账户 facade 要求完整开放订单事实及明确账户/资源覆盖，每个 Feed 使用独立消费流；身份、权限、时钟与来源由 SDK/provider 的合同校验，代理不建立交易授权。

下面的 `account_client`、`market_client`、`resource` 已由调用方配置并启动所属客户端运行时；示例只展示框架读取，不创建凭据或连接配置：

```python
import backtrader as bt
from backtrader.stores import ServiceReadOnlyStore
from bt_api_py.service_market_bindings import ServiceFeedBinding

proxy = bt.ServiceReadProxy(
    account_client,
    {"BTC-USD": ServiceFeedBinding(market_client, resource, "unit", "1m")},
    valuation_currency="USD",
    position_mode="net",
)
store = ServiceReadOnlyStore(proxy)
try:
    store.start()
    store.subscribe("BTC-USD")
    history = store.fetch_history(
        "BTC-USD", timeframe=bt.TimeFrame.Minutes, compression=1,
    )
    bar = store.poll_live("BTC-USD")
    balance = store.get_balance()
finally:
    store.stop()
```

默认历史和实时 bar 投影为框架 `datetime` 及浮点 OHLCV；显式 `preserve_raw_bars=True` 返回原字段的深拷贝。未完成的历史或失效的账户基线会报错，不以空历史或零余额替代。

使用 `store.getdata(...)` 创建 `BtApiFeed` 时，由 Feed 先订阅后读取历史，再投影实时 bar 并去除历史重叠。只读 Store 的 `getbroker()` 及所有写入口均拒绝，不能用它构造 Direct/Gateway 下单链路。账户数据属于原生账户，不能直接当作策略分配余额或持仓。

更高层的框架只读会话在 `backtrader.stores.service_observation`，中立客户端装配归 `bt_api_py.service_observation_assembly`。Runtime 可显式组合这些能力；普通 Direct 不依赖 Runtime。

## 生命周期与来源边界

- facade、代理与客户端运行时遵守所属线程。成功关闭是终态，重新运行须创建新的代理/客户端；不自动重连或回落到 Direct。
- `store.stop()` 负责断开代理，调用方最后关闭自己拥有的共享客户端运行时。清理未确认时保留原对象与资源，不能把异常视为关闭成功。
- bar 历史/实时重叠、顺序、stream epoch 与 sequence 的检查继续由 SDK/代理执行。周期必须匹配；不把来源时间当作时钟资格或交易授权。
- 数量单位、倍数和 valuation currency 明确配置，不猜测持仓模式或混合币种求和。余额/持仓不表示策略分配或 provider 可交易。
- 账户与服务实际可用性须单独验证；合成账户、行情与本地测试只说明该适配链路。

## 第07轮 B 验收记录（2026-10-14）

本轮在 Backtrader 现有 `dev`、基线 `4370013d35a3efef5a26689de1322048121bcd60`
进行。范围为代理、Store/Broker/Feed 接线、两个测试文件、使用记录及 AGENTS 说明，
共8个路径。
前置 Cerebro 收尾修复已单独提交为
`f8f82ae41d09e2ddbbc87d0470b7d3a49193d447`，见
[最终报告生命周期](writer-lifecycle.md)。
本轮接入提交以 `f8f82ae41d09e2ddbbc87d0470b7d3a49193d447` 为直接父提交；
本文件的 Git 历史标识交付提交。SDK 对应 `f85407730606fae93f6c29e4f7b37a99b5b5d76e`，
Gateway 对应 `341c359e93937d0a673ba17b0115a922a36a9227`。

| 检查 | 结果与范围 |
|---|---|
| 代理定向检查 | 20项通过；包括账户完整性、单位/币种、历史分页与实时去重、关闭、周线拒绝及写入口拒绝 |
| 既有接入兼容 | 8项通过；未注入代理的 Store/Broker/Feed 路径及现有 writer 行为 |
| 双服务正常 Cerebro | 1项通过，调用9.76秒，总计13.32秒；真实 Windows spawn、CURVE RPC/PUB/SUB、SDK 与服务宿主 |
| Ruff / Git diff | 本轮 Python 源码和测试 lint、新测试与代理格式、差异空白检查通过 |

集成用例使用实际账户 worker/journal/guard、行情 hub/history、SDK runtime/facade，
仅 provider 数据源与客户端密钥为合成输入。账户连接一次，启动与显式刷新各读一次，
原生开放订单从一项替换为完整空集合。策略收到两根历史 bar 与一根新实时 bar，
重叠 bar 未重复；三个采样的现金、净值、持仓分别为80、105、2.5，最终 writer
真实输出 `End: 105.0`。行情上游启动/关闭各一次，账户会话随服务正常关闭一次；
runtime 清理失败/注销不确定计数均为零，两个子进程正常退出，未使用 terminate/kill。

检查批次各保留1条既有 pytest 配置警告；Windows ZMQ 沿用环境提供的 selector
兼容处理，未改变全局事件循环设置。首次代理用例有一处重复数据夹具内容不一致，
修正后仅重跑失败节点。完整集成先暴露了 Gateway v2 就绪、Cerebro 收尾、账户时钟
三项生产问题，均已分别修复并检查；另修正了未来 K 线及清理计数类型两个测试错误。
失败运行未作为成功证据；通过后未为交付重复检查。

本轮只接受本机合成 provider 的读取接入。真实交易所账户、交易写入、跨账户
订单组、重连完整生命周期、AFI 接入和完整 BT01/BT02 仍需分别验收。
