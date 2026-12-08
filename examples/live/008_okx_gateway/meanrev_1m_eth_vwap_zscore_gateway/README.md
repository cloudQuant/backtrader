# OKX ETH-USDT 1m 滚动 VWAP Z-Score 均值回归策略

- **策略目录**：`meanrev_1m_eth_vwap_zscore_gateway`
- **工作区归属**：`okx-demo-workspace`（`OKX 模拟交易工作区` / `1m 均值回归`，与 CTP 工作区完全隔离）
- **交易环境**：`demo` 模拟交易（OKX `x-simulated-trading: 1`）
- **行情周期**：`minutes` (`compression=1`)
- **交易标的**：`ETH-USDT`

## 离线配置校验

```bash
python run.py --dry-run
```
