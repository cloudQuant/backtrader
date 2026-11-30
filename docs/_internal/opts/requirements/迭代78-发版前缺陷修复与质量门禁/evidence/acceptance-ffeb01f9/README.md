# 迭代 78 最终候选本地证据（主审复核用）

候选 Backtrader commit：`ffeb01f9d57ebd48652a64227fdbfe5f2e233d57`。本归档仅保存该候选的本地执行记录和主审追溯草案；不构成整体验收 PASS 或最终无缺陷声明。原 187 项及新增 N78-01、N78-02、N78-03 已经主审复核，逐项验收结论仍以主审最终记录为准。

- `candidate/`：候选本地离线回归 7552 通过、7 项跳过；本地集成 175 通过；性能两组分别 15、11 项通过、无跳过。具体范围、快照及限制见各报告。
- `quality/`：候选七项本地源码质量检查结果及前后快照；详见 `quality/report.json`。
- `package/`：按原始 `evidence-manifest.json` 的 41 项核验 SHA-256 后复制的安装包及 V2 本地验证日志和报告；不含虚拟环境、wheel 或源码归档。依赖 wheel 有明确复用来源与限制，见原始报告。
- `final-trace-overlay-draft.json` 是主审使用的追溯草案；报告测试文件与 JUnit 的关联属于组级匹配，不能凭测试数量推导 187 项逐项 PASS。草案中原 `/tmp` 路径保留为原始证据指针，本归档另存对应证据。
- 本地结果不代替外部 CI、Windows、SimNow、公开依赖源及远端规则验收；CI 中 dev 安装与 SDK 测试收集的疑点另在独立验证，不能据本归档宣称已解决。
- `reuse-flow/run_final_reuse.py` 是原始执行记录副本。源文件及日志按原始字节复制，不清理空白。

`SHA256SUMS` 包含本目录除其自身以外的全部文件的相对路径与 SHA-256。原 `package/evidence-manifest.json` 另保留包证据原始清单。
