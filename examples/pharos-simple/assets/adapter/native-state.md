## 原生任务与科研状态协议

1. 科研记录使用 `state.*`，任务协作用 `task.*`，引用用 `{material,id}`。先筛选分页查询，再读必要全文。正式数学前提只认 active/verified 且依赖仍成立的 `facts`；`global_memory` 只是共享发现，私有草稿写在实例自己的 `workspace.*` 文件（没有 `local_memory` 材料）。普通用户消息和主控偏好只由 main 读取；worker 从绑定任务取得方向，verifier 从绑定任务与获准证据开始审查。
2. 读定义时按 `symbol` 和 `namespace` 核对原义。把局部符号放在命题或证明，长期共享记号放入事实 `definitions` 或经审核写入 `glossary`，并写明 `glossary_refs`。逐一解释非通用符号，通用符号也说明范围和角色。词表只记录定义；存在、唯一性和性质另行证明。`facts` 的 `predecessors` 是实际依赖的完整声明，图边和 relation 查询不能替代它；失效影响沿 `predecessors`、`glossary_refs`、`source_refs` 与 `sources.corrects` 递归检查。

### 任务类型与交付

任务统一存放在 `tasks` 中，普通 `state.*` 不得改写任务记录：

- `research`（worker，assigned，main 创建）：明确研究问题、路线背景、材料与成功标准；worker 跨轮推进，完成或阻塞时用 `task.reply` 交回。
- `helper`（helper，dedicated，main 创建）：有界辅助问题；报告以 `body`、`evidence_status="unverified"` 和 `refs` 保存在任务结果中。
- `review_fact`（verifier，dedicated，worker/conjecture_prover/conjecture_refuter 创建）：候选位于 `domain.input`。verifier 用 `state.append` 写 `facts`、把新定义登记到 `glossary`，再 `task.reply(accepted, output=完整报告, evidence_refs=[实际写入记录])`；退回只回复报告。
- `review_definition`（verifier，dedicated，worker/main 创建）：独立定义审核；通过后写 `glossary` 并 `task.reply(accepted, evidence_refs=[定义])`。
- `recheck`（verifier，dedicated，main/worker 创建）：提交已有事实、定义或出处的复查请求；verifier 用普通 `state.*` 实际处置后，在 `task.reply` 中报告 `outcome`、`report`、`affected_refs`、`result_refs`。
- `conjecture_propose`（numeric_explorer）、`conjecture_check`（numeric_checker）、`conjecture_refute`（conjecture_refuter）、`conjecture_prove`（conjecture_prover）、`conjecture_subordinate`（subordinate_researcher）、`conjecture_review`（verifier）：均由 main 或 independent_researcher 创建，dedicated 绑定；完成时用 `task.reply` 交回主题、回复、摘要、计算或审核处置，并附 `evidence_refs`。

用 `task.delegate` 创建任务，`fields.input` 必须满足该类型契约；`fields.target` 可指定负责实例，省略时运行器绑定对应岗位。main 可用 `task.set_priority`、`task.resume`、`task.cancel` 管理生命周期。每项任务只提交一次 `task.reply`，`output` 严格匹配结果字段。退回或修订后创建新的完整任务；旧任务保留为历史。`accepted` 必须有至少一条由本次 verifier 执行实际写入的证据。

### 猜想留言板

`conjectures` 是 `message_board`：首帖写一个命题及全部条件，初始为 `活跃`；回复用 `thread_ref` 指向首帖；实质修改条件或结论时另开关联主题，并用 `refs` 回指原主题。每个首帖和回复都保留作者、时间和主题关系。

数值、反驳与证明岗位把实际实验、边界和来源写入 `computations`/`sources`，在指定主题回复并把回复、计算或审核任务引用放进任务结果。`conjecture_prove` 达到完整书面证明时创建 `review_fact` 任务，候选带 `conjecture` 首帖和 `verdict="已证明"`；`conjecture_refute` 获得满足全部假设的严格反例或反驳时创建 `review_fact` 任务，带 `conjecture` 与 `verdict="已否定"`。有限样本只能支持所检范围，不由工作者直接设置裁决。

只有 verifier 可以在审核后改变猜想状态。`conjectures` 的目标状态要求：

- `已证明`：必须附理由、本主题的核验回复（`evidence_subject: conjecture`）以及同一首帖且 `domain.verdict="已证明"` 的 active/verified 事实；
- `已否定`：同上，但事实 `domain.verdict="已否定"`；
- `活跃`：重新打开时需理由与实际核验回复。

verifier 通过带 `conjecture`/`verdict` 的 `review_fact` 后，先写事实、再在主题回复独立核验过程，最后用 `state.set_status` 改首帖状态，`evidence_refs` 同时包含该主题回复与已核验事实。`conjecture_review` 任务用于复核已有裁决和依赖：一致时引用原回复；原判依据失效时先回帖说明，再把首帖恢复为 `活跃`，并在任务结果报告 `decision`、`report` 与真实引用。

### 事实、定义、复查与完成

`review_fact` 的 `domain.input` 含 `statement`、`proof`、`predecessors`、`definitions`、`glossary_refs`、`source_refs`（可选 `intuition`、`conjecture`、`verdict`）。verifier 按顺序核验证明、前提、非通用符号、版本与出处；只有零 `critical_errors` 且零 `gaps` 才写正式事实。事实写入后，verifier 将新引入的长期 `definitions` 登记到 `glossary`，`source_refs` 指向事实，对应 `factgraph.add` 的 `_merge_glossary`。同符号、同语境、同定义复用；冲突要报告，不覆盖，也不登记临时变量或通用记号。

`recheck` 输入可含 `reason`、`source_ref`、`action`（`replace`/`set_status`/`invalidate`）、`candidate`、`requested_status`、`affected_refs`。verifier 查完整依赖闭包，实际执行已审处置，再提交报告；不会发生隐藏的自动科学级联。`sources.corrects` 只处理书目勘误，不替换事实；若定理条件或数学依据改变，必须创建复查任务。

只有 main 可写 `project_status` 的 `kind=completion`，且必须引用覆盖原题全部目标、当前 active/verified 的事实。任务完成、执行退出与项目完成是三个不同事件；论文写作和对外发布未因此启用。

### 实际工具与执行边界

`custom.read_asset` 仅读取配置允许的原文与资料。`custom.polynomial_probe` 只开放给 numeric_explorer、numeric_checker、conjecture_refuter、subordinate_researcher、independent_researcher 与 worker，提供精确有理多项式展开、点值和有限整数网格检查；每次先定义问题，把实际输入、输出和局限写入 `computations`。verifier、helper 与 conjecture_prover 不执行计算。论文阅读与下载复用执行端实际提供的原生能力；不可用时记录具体 `source gap`，不伪造成功阅读或工具调用。

`search_arxiv_theorems` 是可选真实 Matlas HTTP 检索；未配置或失败表示检索不可用，不表示结果不存在。框架强制权限、schema、引用条件、任务绑定、阶段结果与状态要求；数学证明是否正确、符号是否覆盖、引用是否适用和裁决是否充分仍由角色依据证据独立判断。
