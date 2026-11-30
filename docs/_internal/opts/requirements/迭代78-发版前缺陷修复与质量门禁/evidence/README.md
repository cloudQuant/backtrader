# 审查证据说明

日期 2026-11-30；对象为主文档记录的 a1863c238。七份原始 JSON 是委托子审结果，findings.json 是主审复核后的归一记录。原始 finding 分级与主审不同的，保持原始记录不改，以主审报告为准。

`*.py.txt` 是最小离线复现源文本，不是产品代码或已通过的修复测试。需重跑时复制到新的临时目录并审阅：核心 `mixed_probe` 依赖同目录 `core_probe`；运行时以本仓根作为 cwd、`PYTHONPATH` 指向本仓，并使用用户 Anaconda base Python。Direct 两个脚本会创建并关闭它们自己的临时合成状态，不能替换成实际策略目录。`probe_testops` 仅在其新建 toy Git 仓允许分支切换，禁止改指向本仓。研究探针只在临时 CSV 内删一行。

`*-independent.log` 是主审再次执行的输出；归档时只去除了行尾空白，未裁剪内容，原字节保留于 /tmp/backtrader-ocr-20261130。失败断言和错误结果恰是缺陷证据，不可读作 PASS。release/core/backbroker/live/feedstore/testops/research.json 内列出的测试切片由对应子代理运行，非整期统一套件。Ruff、Black、mypy 日志仅代表静态门禁。

OCR 全量候选规则保存于 all-rules.json；review-coverage.json 对每个候选明确 reviewed/skipped。未完整阅读的文件即使局部发现缺陷也仍为 skipped。原始大预览与构建制品保留在 /tmp/backtrader-ocr-20261130，未把整个工作区临时副本纳入仓库；manifest.json 记录本目录交付文件哈希及原始预览哈希。

中文 Markdown 使用 UTF-8 BOM；本机严格解码与替换符检查可执行，Windows PowerShell 5.1 默认读取尚未执行，标为 NOT_RUN。
