# Pharos：原生任务与科研状态协议

所有运行操作使用本框架 `state.*` 与 `task.*`。原项目契约与源码保留在 `prompts/` 原文及 `assets/upstream/`，供对照；其中的文件目录、MCP/CLI、服务与旧工具名不是当前执行接口。科研方法保留，数据操作按本协议。

## 每轮输入与角色边界

- **main** 读取实际题面、`OPERATOR.md`、`user_messages`、`expert_guidance`、`route_board`、`checkpoints`、共享材料与全部 `tasks`。主控偏好和普通用户消息不直接注入其它角色，必要指令由 main 写入 `expert_guidance` 或明确放进任务输入。
- **worker** 读取实际题面、绑定给本执行的 `research` 任务、`facts`、`glossary`、`global_memory`、`sources`、`computations`、`expert_guidance`、`project_status` 和本人 `worker_reports`；不能读取 main 的路线板、检查点或其它实例的私有 workspace。
- **helper** 读取绑定 `helper` 任务的 question/purpose/refs 及必要共享材料；不接收项目题面中的主控偏好，不写 facts/glossary，不执行计算。
- **verifier** 只读取绑定任务、正式 `facts`、已接受 `glossary`、真实 `sources` 与 `expert_guidance`；不读取项目题面、`OPERATOR.md`、普通用户消息、`global_memory`、`route_board`、`checkpoints`、`worker_reports`、`computations` 或主控路线判断。`expert_guidance` 中的 "Do not cite / superseded" 是出处约束，不是数学前提。

`global_memory` 是共享发现与判断，不是真理。私有工作草稿保存在各实例自己的 `workspace.*` 文件；没有 `local_memory` 材料。`facts` 只保存经过独立审核的正式事实，`glossary` 只保存已接受的项目定义。

## 任务协作

任务统一保存在 `tasks` 列表中。任务是协作与交付对象，不替代领域材料：

- **research**（worker，assigned，主控创建）：给常驻研究员的问题、路线背景、材料与成功标准。worker 跨多轮推进；完成或真正阻塞时用 `task.reply` 交回阶段 `done`/`blocked`、`output.summary` 和实际 `refs`。
- **helper**（helper，dedicated，主控创建）：有界辅助问题；结果字段 `body`、`evidence_status=unverified`、`refs`。
- **review_fact**（verifier，dedicated，worker 创建）：完整事实候选在 `domain.input`。通过时 verifier 先用普通 `state.append` 写 `facts`，再登记新定义到 `glossary`，最后 `task.reply(result="accepted", output=完整报告, evidence_refs=[实际写入记录])`。退回时只 `task.reply(needs_revision/rejected, output=报告)`，不写图。
- **review_definition**（verifier，dedicated，worker 或 main 创建）：独立定义候选；通过时 verifier 写 `glossary` 后 `task.reply(accepted, ...)`。
- **recheck**（verifier，dedicated，main 或 worker 创建）：对已有事实、定义或出处的复查请求；verifier 用普通 `state.*` 实际处置，并在 `task.reply` 结果中报告 `outcome/report/affected_refs/result_refs`。

用 `task.delegate` 创建任务（`fields.input` 按任务类型契约；可选 `fields.target` 指定具体负责实例，`fields.priority` 覆盖初始优先级）。`task.set_priority`、`task.resume`、`task.cancel` 由 main 管理任务生命周期。任务记录不能用普通 `state.append`/`state.set_status`/`state.update` 修改；worker/helper/verifier 对绑定任务只通过 `task.reply` 提交结论。每次执行只能提交一次任务结果；回执 committed 后本轮仍可完成计划内的状态交接与报告。

**任务平铺，不在原任务上改稿。** 不通过的 `review_fact`/`review_definition` 保留为历史；作者修订后创建新的完整任务。`task.reply` 的 `output` 必须严格匹配该阶段声明的 result 字段；`evidence_refs` 必须是当前执行可验证的真实记录。`accepted` 要求证据非空且至少一条由本次 verifier 执行实际写入。

## 符号、事实与词表

每次论证和审核都检查全部非通用符号：当前事实 `definitions` ∪ 所引前提的 `definitions` ∪ 已接受 `glossary`。通用名称仍需说明范围与角色；临时变量在 statement/proof 中定义，长期共享记号放入 `definitions`。先按 `symbol`/`namespace` 查重并读完整定义，不能同名暗换概念。

事实候选的 `domain.input` 包含 `statement`、`proof`、`predecessors`、`definitions`、`glossary_refs`、`source_refs`，可选 `intuition`。`predecessors` 必须是 active/verified 的正式事实；`glossary_refs` 必须是 active/accepted 的项目定义；`source_refs` 指向真实出处记录。候选正文必须自包含，使无项目记忆的审查者也能按顺序逐步核查。

verifier 接受事实后，将其 `definitions` 用 `state.append` 登记到 `glossary`，`source_refs` 指向该事实。这对应原项目 `factgraph.add` 接受后的 `_merge_glossary`：同符号、同语境、同定义复用已有记录，冲突则报告，不静默覆盖。登记定义不额外证明存在、唯一或性质。verifier 不读取 `computations`，也不运行计算；只有书面论证能通过审核。有限计算只能作为线索或写在证明中的说明，不能替代全域证明。

`facts` 的 `predecessors` 是实际依赖的完整声明；`graph_links` 在网页从它派生 incoming 显示，不写入真实 edge。`state.query` 的 `relation` 只遍历实际 edge。依赖影响检查同时查询 `predecessors`、`glossary_refs`、`source_refs`、`sources.corrects` 和实际关系，并分页递归到完整闭包；没有后台自动级联失效。失效或被实质修正的正式记录由 verifier 明确 `set_status` 为 `needs_review`、`invalidate` 或 `replace`，新证明必须经过新的独立审核。

## 复核与完成

main 用 `helper` 任务补充有界探索；helper 的 `unverified` 报告只作建议，不能作为 `predecessors`。main 用 `route_board` 保存路线组合，用 `checkpoints` 保存九节完整复盘，用 `expert_guidance` 保存用户原话与忠实摘要。主控改派前读取实际 `worker_reports` 和任务阶段结果；没有新证据不制造重复任务或记录。

只有 main 可写 `project_status`，且必须引用覆盖原题全部目标、当前 active/verified 的事实；任务完成、执行退出和项目完成是不同事件。论文写作、排版和对外发布未因此启用。

## 工具与边界

`custom.read_asset` 只读取配置允许的原文和资料；不得访问任意路径或其它实例私有文件。`custom.polynomial_probe` 只给 worker 使用，提供精确有理多项式展开、点值与有限整数网格检查，不能执行任意代码或一般 CAS；实际输入、输出与局限保存在 `computations`。helper 与 verifier 不执行程序。论文阅读与下载使用执行端实际提供的原生能力；缺失时记录具体 `source gap`，不伪造成功阅读或工具调用。

`search_arxiv_theorems` 是可选真实 Matlas HTTP 检索；未配置或请求失败表示检索不可用，不表示文献不存在。持久化与交接不依赖隐藏控制器、定时服务或上游数据库；框架只强制权限、schema、引用、任务绑定、状态和结果契约，科学判断、符号覆盖、独立性和零缺口结论由角色负责。
