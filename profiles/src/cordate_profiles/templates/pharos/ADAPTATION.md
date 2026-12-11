# Pharos：原项目行为与原生配置映射

基准是原项目固定提交 `aa0b72e4a7211311a3156ef7d993cd3be9f57445`，不是本框架的旧配置。原文清单在 assets/upstream/manifest.json；补存同一提交的 pharos/core/factgraph.py 与 pharos/gateway/server.py，用于核对接受后词表合并、审核入口和共享反馈。已有原文及许可未改动。

现行完整科研映射、权限、工具必要性与差异见本例 [README.md](README.md)；逐项跨方案审计和迁移见 [upstream-profile-fidelity.md](../../docs/upstream-profile-fidelity.md)。运行入口为 native_*.md，保留原科学段落；原 prompts/main.md、worker.md、verifier.md 仍是逐字档案。

| 原项目证据 | 发现的旧适配差异 | 当前修正 |
| --- | --- | --- |
| core/factgraph.py: add → _merge_glossary | facts.definitions 未形成共享词表闭环 | verifier 晋升后登记 glossary，source_refs 指向事实；main 恢复漏登 |
| gateway/server.py 的提交/审核入口 | 旧 proposals 包装与新权限混用 | 直接向目标材料 state.propose，同 ID 晋升和版本修订 |
| worker 契约的 adaptive control loop | 运行稿过度压缩方法、深度、反馈与符号纪律 | 恢复原科学段落，改写状态动作；非平凡结论先查文献和已有事实 |
| main 契约的 two exploration lanes | 辅助探索丢失或弱化 | 原生 helper 任务与未审核报告，不能代替 worker 的证据路线 |
| verifier 契约的 sequential/reference/report | 只留短摘要与旧写入路径 | 保留顺序验证、上下文定义、严格零错误/零缺口规则，输出完整原生报告 |
| 撤销、出处版本与事实前提 | 仅看当前标签会遗漏失效影响 | 精确引用、当前直接条件与显式 recheck 任务，科学闭包由角色核对 |

状态层现在保证提案版本与晋升正文不变，不再把“逐字复制候选”描述成模型职责。它不保证证明正确、不自审、报告科学充分、所有定义都及时登记，或已存在后继的自动级联失效。

main/worker/helper/verifier 继续由框架循环和触发管理。运行器只补充通用 task_completion.after_round 选项：任务已完成时让当前轮做完后续交接、确认退出再关闭；默认行为、限额和显式停工不变。两个 verifier 启用它以完成词表回流，不增加项目专用控制器。原项目的精确时钟、服务健康修复、文件目录和论文流水线没有装载；当前范围与限制明确写入运行提示词。不额外引入控制器或科研状态服务。

二次核对进一步恢复：main 续接自己的会话，科研角色保持冷启动；主控 OPERATOR/普通消息不注入 worker/helper/verifier；verifier 只审绑定命题而不读取总课题。论文下载/正文阅读复用执行端原生能力，不增加方案工具；替换事实后的新定义同样回流 glossary。Pharos helper 可读实际路线/报告，worker 只读自己的报告。详见跨方案核对报告的二次审计表。
