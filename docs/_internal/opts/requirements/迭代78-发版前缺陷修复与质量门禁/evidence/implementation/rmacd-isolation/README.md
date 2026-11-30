# 迭代 78 · RMACD/TRVI 回归基线隔离证据

本对照使用同一份 Backtrader 源码快照、同一公开 XAUUSD_M15 数据及策略，只有 TRVI 单个指标文件分别为 `0dbf0f86b` 版本和修复版本；源码清单、被替换文件、数据与策略 SHA 记录在 `manifest.json` 和 `comparison-summary.json`。两次均以 runonce 模式独立进程运行，结果仅证明该离线快照，不代表整期或发布验收。

本策略使用 tick volume，历史 volume 来源修复不影响此次差异。独立根据四根 OHLCV 项的 1、8、8、1 权重计算分子和分母，再按 26 根原始值从旧到新施加 1 至 26 权重，最后以近期权重 4、3、2、1 求四根 TRVI 信号。四个时点的修复值与独立期望误差小于 1e-12，旧权重方向不匹配。买入计数从 656 变为 653；完整旧/新指标、买卖计数、持仓轨迹和离线策略日志分别见 `old-result.json`、`new-result.json`、`old-strategy.log`、`new-strategy.log`。events 为策略计数或仓位变化，不是交易所订单事实。

`snapshot.py` 和 `run_case.py` 保存快照及对照方法，执行路径依赖本机环境；此目录不保存完整源码副本。固定预期仅针对该直接受影响测试，容差不变；最终候选仍需统一回归。
