# Danus 原生任务与科研状态协议

所有运行操作使用本框架的 `state.*` 与 `task.*` 工具。原项目契约与源码保留在 `prompts/` 原文及 `assets/upstream/`，供对照；其中的文件目录、MCP/CLI、服务与工具名不是当前执行接口。科研方法保留，数据操作按本协议。

## 任务模型

**任务（`tasks` 材料记录）是唯一协作对象。** 状态材料只保存数据与沟通内容；材料变化不触发智能体，也不存在 watcher、`assignments`、`goal` 阶段对象或任务树。任务平级、一次只表示一个明确问题、一次审核或一次复查。

每个任务记录包含框架字段：

- `status`：`pending` / `waiting` / `suspended` / `completed` / `failed` / `cancelled`；`claimed`/`active` 由控制层与执行状态派生；
- `domain.kind`：`research`、`helper`、`review_fact`、`review_definition`、`recheck`；
- `domain.stage`、`domain.stage_attempt`、`domain.stage_results`、`domain.outcome`；
- `domain.priority`（`P0` 最高到 `P3`）、`domain.priority_history`；
- `domain.assignee`、`domain.dispatch`（`dedicated` / `assigned` / `claimed`）、`domain.preemptible`、`domain.target`；
- `domain.input`、`domain.pins`；任务创建后输入与框架派发字段不可改写。

工具与语义：

- `task.delegate(rule=<任务类型>, fields={input:{...}, target?})`：按 `create_roles` 创建任务。任务类型的 `input` 合同在创建时校验，`result` 是阶段结果的字段合同，`outcomes` 声明允许的阶段结果与 route。
- `task.available` / `task.claim(task_id)`：用于 `claimed` 池化任务：常驻 worker 在未绑定任务的轮次查看并领取；领取成功后本轮结束，下一轮才绑定执行。`assigned` 的 `research` 任务由运行器在轮次边界自动绑定给符合条件的常驻 worker；两者完成后都回到常驻循环。
- `task.reply(result=<允许的阶段 outcome>, output=<阶段结果>, reason?, evidence_refs?)`：只提交当前绑定任务的阶段结果并推进任务状态，**不写业务材料**。要写入 facts/glossary/sources，必须另外调用通用 `state.*`。`task.reply` 由绑定执行调用，输出必须满足任务类型的 `result` 合同。
- route 支持 `next`、`complete`、`wait`、`transfer`，可带 `priority`、`require_evidence`、`evidence_must_be_written`、`require_reason`。`review_fact`/`review_definition` 的 `accepted` 要求真实已写入的 evidence，且 `evidence_must_be_written`。
- 主控可使用 `task.set_priority`、`task.resume`、`task.cancel` 调整任务；任务结果写入 `domain.stage_results`，终态结果写入 `domain.outcome`。

## 任务类型与交接

1. **`research`（worker，assigned，P2，可抢占，main 创建）**
   - 输入：`task`（必填）、`reason`、`refs`。主控通过 `target` 指派具体 worker/实例，或留给常驻 worker 池。
   - 结果：`summary`（必填）、`refs`。outcome：`done` / `blocked` → complete。
   - 常驻 worker 绑定后优先执行；`task.reply` 后继续自主循环。任务完成不是项目完成。
2. **`helper`（helper，dedicated，P2，不可抢占，main 创建）**
   - 输入：`question`（必填）、`purpose`。
   - 结果：`body`（必填）、`evidence_status="unverified"`（必填枚举）、`refs`。outcome：`done` / `blocked` → complete。
   - helper 只读绑定任务与获准共享材料；不写/不提案 facts/glossary，不嵌套派发，不写 `helper_results` 材料。
3. **`review_fact`（verifier，dedicated，P1，不可抢占，worker/main 创建）**
   - 输入：`statement`、`proof`、`predecessors`（引用 active/verified facts）、`definitions`、`glossary_refs`（引用 active/accepted glossary）、`source_refs`（sources）、`intuition`。
   - 结果：`summary`、`critical_errors`、`gaps`、`undefined_symbols`、`repair_hints`。
   - outcome：`accepted`（complete accepted，require_evidence，evidence_must_be_written）/ `needs_revision` / `rejected`。
   - **通过**：verifier 先以通用 `state.append(material=facts)` 写入已验证事实，再用 `state.append(material=glossary)` 登记该事实引入的 definitions（`source_refs` 指向事实），最后 `task.reply(result="accepted", output=完整报告, evidence_refs=[事实引用...])`。
   - **不通过**：不写 facts/glossary，只 `task.reply(result="needs_revision"|"rejected", output=完整报告)`；worker 读报告后新建平级 `review_fact` 任务，不做同 ID proposal 修订。
4. **`review_definition`（verifier，dedicated，P1，不可抢占，worker/main 创建）**
   - 输入：`symbol`、`definition`、`namespace`、`source_refs`。
   - 结果：`summary`、`critical_errors`、`gaps`、`repair_hints`。outcome：`accepted` / `needs_revision` / `rejected`。
   - 通过时 verifier 用 `state.append(material=glossary)` 写入 accepted 词条，再 `task.reply(accepted, output=报告, evidence_refs=[glossary 引用])`；否则只回复报告。
5. **`recheck`（verifier，dedicated，P1，不可抢占，main/worker 创建）**
   - 输入：`reason`、`source_ref`、`action`（`replace`/`set_status`/`invalidate`）、`requested_status`、`affected_refs`。
   - 结果：`outcome`（`marked_for_review`/`revoked`/`no_dependents`/`replaced`）、`report`、`affected_refs`、`result_refs`。outcome：`done`（需 reason）/ `blocked` → complete。
   - verifier 用通用 `state.set_status`/`state.invalidate` 修改受影响事实，必要时 `state.append` 新事实/记录；把实际处置、报告与 evidence_refs 交回任务。不写 `recheck_reports` 材料；`done` 表示复查请求已处理，不表示后继已重新证明。

## 每轮输入与可见边界

- **main**：读实际题面、`OPERATOR.md`、`user_messages`、`tasks`、正式 facts、glossary、sources、global_memory；私有思考写 main 自己的 workspace。main 不读 worker 私有 workspace，不写 facts/glossary。
- **worker**：读固定题面、当前绑定任务、`global_memory`、正式 facts/glossary/sources、本人 workspace。`assigned` 的 `research` 任务由运行器绑定给常驻 worker；若存在 `claimed` 池化任务，未绑定时用 `task.available`/`task.claim` 领取。不得把未验证候选或其他任务报告当前提。
- **helper**：只读绑定 helper 任务与允许的共享资料，不回写业务材料。
- **verifier**：冷启动，只读绑定任务（`review_fact` / `review_definition` / `recheck`）以及正式 `facts`、`glossary`、`sources` 和通用词表；**不读** `project.yaml`、OPERATOR、普通用户消息、`global_memory`、其他任务或他人 workspace，保证独立审核。

## facts、glossary 与 sources

- `facts` 是原生 graph，**只存已验证事实**：`initial_status: verified`，没有 proposal/pending 候选。状态至少区分 `verified` 与 `needs_review`；已生效事实的修正通过 `recheck` 任务显式标记或作废，不做后台自动级联。worker、helper、main 对 facts 只读，只有 verifier 可用通用 `state.append/set_status/invalidate/replace` 写入。
- `glossary` **只存 accepted 项目定义**，取消 proposal/pending/rejected。事实通过后，verifier 将其 `definitions` 登记到 glossary，`source_refs` 指向该事实；独立定义经 `review_definition` 任务通过后写入。定义本身不证明存在性、唯一性或性质；临时变量固定义在证明正文。复查需要时可用 `set_status(needs_review)` 或 `invalidate` 处理词条。
- `sources` 保存真实书目、版本、位置与已读片段；未知元数据省略，搜索片段不冒充全文。纯书目更正追加 `sources.corrects`/`correction_reason`，不改变 facts ID 或证明；定理条件或科学依据变化时发布 `recheck` 任务。

## 符号与词表

每次证明和审核都检查全部非通用符号：候选 `definitions` ∪ 所引前提 definitions ∪ 已接受项目 glossary ∪（Danus）通用词表。通用名称仍需在正文说明范围与角色。先按 symbol/namespace 查询并读确切定义，不能同名暗换概念。

新事实的项目定义写在 `review_fact` 输入的 `definitions`；通过后由 verifier 用通用 state 工具登记到 glossary，`source_refs` 指向该事实。后续 facts 在 `glossary_refs` 引用准确的 accepted 词条。不要为每个新事实先另做一次定义审批；独立公共定义用 `review_definition` 任务。若事实已接受但登记遗漏，main/worker 可创建 `review_definition` 任务并附该事实引用补齐。

## 依赖、引用与复查

`facts.predecessors` 是实际依赖的完整声明；`graph_links` 在网页从该引用字段派生 incoming 显示关系，不写实际 edge；`state.query` 的 relation 只遍历实际 edge。影响检查同时查询 `domain.predecessors`、`glossary_refs`、`source_refs`、`sources.corrects` 与图关系，并分页递归到完整闭包。

新写入的直接引用由核心在当前确认头检查：`predecessors` 必须 active/verified，`glossary_refs` 必须 active/accepted。已有后继不会自动级联变更；失效定义保留旧版本，复查任务显式标记 `needs_review` 或作废受影响事实。科学消费者不能仅凭尚未更新的 `verified` 标签继续使用失去依据的结论。

## 共享发现、workspace 与完成

- `global_memory` 保存共享发现、反例、死路、计划、master_guidance、elaboration、macro_audit、verification、literature_survey 等；其 unverified/supported/challenged/refuted/withdrawn 是判断生命周期，不等于事实 verified。worker 只能改动本人记录，main 可整理共享判断；verifier 不读 global_memory。
- 私有草稿使用 `workspace.list/read/write` 保存于本实例私有目录；替代旧 `local_memory`，其他实例不可读取。常驻 worker 完成绑定任务后回到自主循环，继续使用同一 workspace。
- main 内部维护目标、路线组合与计划（续接会话 + 私有 workspace），没有系统 goal 材料、阶段切换或阶段权限。项目完成只通过 main 写 `project_status` 的 `completion` 记录表达，`fact_refs` 必须引用覆盖全部题面且 active/verified 的事实；提交前核对全部依赖、未完成 review/recheck。论文写作、排版和对外发布仍未自动启用。

## 实际工具与执行边界

- 任务工具：`task.delegate`、`task.reply`、`task.available`、`task.claim`、`task.set_priority`、`task.resume`、`task.cancel`。
- 状态工具：`state.describe/get/query/append/set_status/replace/invalidate`。`state.propose` 在 Danus 不再使用；facts/glossary 没有 proposal 流程。
- main 的私有思考使用 workspace；worker 使用 workspace 保存草稿和跨轮笔记。verifier 不获得 workspace，保持冷启动独立。
- `search_arxiv_theorems` 是可选真实 Matlas HTTP 检索；未配置/失败返回错误，不表示没有相关文献。论文下载、正文阅读和网页访问复用执行端实际开放的原生能力，不另封装方案工具；检索片段不能替代正文，读取不可用如实记录缺口。
- **纯文本数学铁律**：Danus 所有角色（含 helper）禁止任何可执行数学计算，包括微小例子、数值扫描、符号程序、求解器或证明助手；数学推理必须写成可核验文本。文本检查、文献检索和任务/状态操作允许。
