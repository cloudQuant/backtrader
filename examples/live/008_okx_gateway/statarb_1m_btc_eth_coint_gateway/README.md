# OKX BTC-ETH 1m 滚动 OLS 协整中低频统计套利策略

- **策略目录**：`statarb_1m_btc_eth_coint_gateway`
- **工作区归属**：`okx-demo-workspace`（`OKX 模拟交易工作区` / `1m 中低频套利`，与 CTP 工作区完全隔离）
- **交易环境**：`demo` 模拟交易（OKX `x-simulated-trading: 1`）
- **行情周期**：`minutes` (`compression=1`)
- **交易标的**：`BTC-USDT, ETH-USDT`

## 离线配置校验

```bash
python run.py --dry-run
```
