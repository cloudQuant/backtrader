# 本轮完整委托审查指令

用户要求：继续 open-code-review 委托模式全面检查，不能再抽样；完成剩余核心代码、脚本及活动调用方的深入审查，把确认问题补充到迭代78计划、任务卡与验收方案。主代理拥有最终决策。本轮只审查和规划，不改产品、测试、构建或 Git 状态。禁止新开子代理（主线程统一控制不超过30并发）。

仓库 /Users/yunjinqi/Documents/new_projects/backtrader，文档 HEAD cf429d5aa；产品基线 a1863c238，只有文档提交差异。先读适用 AGENTS.md、职责规范当前顶部，以及 /tmp/backtrader-ocr-20261130/rules.json 的完整 OCR Python/工作流规则。读取分配批次 JSON 中 rules_file 指向的逐路径规则。当前已知30项见 docs/_internal/opts/requirements/迭代78-发版前缺陷修复与质量门禁/evidence/findings.json，避免重复计数；已知 abs/runonce 是 K78-01。

Python 全部使用 /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python。Git 一律 git --no-pager。不调用 Superpowers。不修改产品/测试/构建或用户文件；可以在 /tmp/backtrader-ocr-full-20261130 下写纯合成复现及报告。不得执行真实凭据/交易/发送邮件/消息、真实策略状态、.env、私密捕获或 retained host 的读取和修改。涉及跨仓接口仅只读公开源码，先读架构与该仓 AGENTS/README。不运行真实脚本中的删除/分支切换/联网操作，必要时临时toy仓或替身验证。用户已允许破坏式MRO/API重构，不能把已批准移除本身当bug。

## 必须达到的完整性

对批次清单每个文件，完整读完源文本（大文件分块读，检查输出未被截断），理解所有函数/类/分支及实际调用关系。不可仅做 rg、AST索引、编译、工具扫描或前几百行就标 reviewed。不要限定10-15分钟；不要因发现足够问题而提前停下。你的任务直到分配清单全部完成才交付。若上下文不足，及时写检查点，在后续上下文继续；若确实阻塞，逐文件如实标注，不伪报完成。

每个文件记录路径、基线sha256、实际读到的完整行段、职责摘要、核对的关键不变量/边界、调用方或测试证据、结论及关联finding。小型导出/空init也要记录真实职责；测试需核对断言能检测失败、数据/基准是否偷用未来、被测对象身份、skip/弱断言及活动API兼容。重复样板可提炼共同规则，但每个文件仍要全文检查其差异，不能把文件族抽样结果外推。

确认问题要说明可触发条件、实际调用链、影响、path与精确行号、已有保护为何无效、最小合成复现或直接可核实的源事实。对普通功能缺陷尽量安全运行最小复现。禁止凑数量、无调用证据的泛化风险、无测量的性能结论。疑点单列 uncertain；被具体证据反驳的误报不写confirmed。指示器应以自身文档/数学定义为准，含proxy/approximation的明确声明不能误报为未复刻原算法。框架设计历史上有意行为要区分缺陷与建议。

CPU测试保守：不得同时跑全套/大量xdist，多进程最多2；可跑小定向测试。本机 pytest 可能重复注册 --timeout，需识别后使用 -p no:timeout 或 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1，并记录没有收集/插件失败不是测试PASS。测试通过不证明未覆盖路径正确。

## 输出

独占写 /tmp/backtrader-ocr-full-20261130/<batch>.json；复现名以 batch 为前缀。执行期间增量保存以便主线程看到进度。格式：

```json
{"batch":"...","baseline":"cf429d5aa","status":"complete","files":[{"path":"repo-relative","sha256":"manifest hash","line_count":1,"read_ranges":[[1,1]],"status":"reviewed","responsibility":"具体职责","checks":["实际核对的不变量与边界"],"callers_or_tests":["实际核对的文件/函数或命令"],"finding_ids":[],"conclusion":"具体结论或问题索引"}],"findings":[{"id":"batch-01","title":"...","path":"...","start_line":1,"end_line":2,"severity":"high|medium|low","category":"bug|security|performance|maintainability|test|style|documentation|other","trigger":"...","call_chain":"...","evidence":"实际验证","impact":"...","fix":"...","acceptance":"...","known_duplicate":"F78-xx或空","repro_script":"/tmp/...或空"}],"uncertain":[],"checks":[{"command":"...","result":"..."}],"gaps":[]}
```

最终消息只报完成文件数/发现数/报告路径/未解决范围，避免长篇重复报告。主代理将独立复核、去重和更新文档；你不修改迭代78文件。


## 用户后续范围变更

用户随后要求不再审核 tests；所有未完成测试审查均停止。此文件前面的原始要求只用于追踪审查过程，最终范围以 review-coverage.json 的 final_scope 为准。
