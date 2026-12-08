# OKX BTC/ETH/SOL 1m 截面动量多空篮子 + Tick 执行策略 (MixBroker)

- **策略目录**：`mixbroker_1m_btc_eth_sol_basket_gateway`
- **工作区归属**：`okx-demo-workspace`（`OKX 模拟交易工作区` / `1m MixBroker 中频`，与 CTP 工作区完全隔离）
- **交易环境**：`demo` 模拟交易（OKX `x-simulated-trading: 1`）
- **行情周期**：`minutes` (`compression=1`)
- **交易标的**：`BTC-USDT, ETH-USDT, SOL-USDT`

## 离线配置校验

```bash
python run.py --dry-run
```
