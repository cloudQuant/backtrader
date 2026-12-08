# OKX-Binance BTC-USDT 高频跨所套利策略 (Simulated Gateway)

- **策略目录**：`hf_arb_okx_binance_btc_gateway`
- **工作区归属**：`okx-demo-workspace`（`OKX 模拟交易工作区` / `高频套利与做市`，与 CTP 工作区完全隔离）
- **交易环境**：`demo` 模拟交易（OKX `x-simulated-trading: 1`）
- **行情周期**：`ticks` (`compression=1`)
- **交易标的**：`BTC-USDT`

## 离线配置校验

```bash
python run.py --dry-run
```
