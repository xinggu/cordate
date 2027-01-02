# Danus：原项目行为与原生任务配置映射

基准是原项目固定提交 `6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c`，不是本框架的旧配置。原文清单在 `assets/upstream/manifest.json`；补存同一提交的 `danus/core/factgraph.py` 与 `danus/gateway/server.py`，用于核对接受后词表合并、审核入口和共享反馈。已有原文及许可未改动。

现行科研映射、权限、任务模型与差异见本例 [README.md](README.md)；逐项跨方案审计和迁移见 [upstream-profile-fidelity.md](../../docs/upstream-profile-fidelity.md)。运行入口为 `native_*.md`，保留原科学段落；原 `prompts/main.md`、`worker.md`、`verifier.md` 等仍是逐字档案，不执行。

| 原项目证据 | 旧适配差异 | 当前任务模型 |
| --- | --- | --- |
| `core/factgraph.py` add → `_merge_glossary` | 候选与正式事实混在 facts 的 proposal 中；通过后登记词表 | facts 只存已验证事实；`review_fact` 任务通过后，verifier 先 `state.append(facts)`，再 `state.append(glossary)`（`source_refs` 指向事实），最后 `task.reply(accepted, output=完整报告, evidence_refs=[事实])` |
| `gateway/server.py` 提交/审核入口 | 用 proposal 状态 + `review_feedback` 晋升同 ID | 候选放在 `review_fact` 任务的 `domain.input`；verifier 冷启动按绑定任务独立审核；报告写入任务阶段结果，不再有 `review_feedback` 材料 |
| worker 契约的 adaptive control loop | 旧稿以 `assignments` 驱动，候选经 `state.propose(facts)` | worker 常驻自主循环：有绑定任务先做；`assigned` 的 `research` 任务由运行器绑定给常驻 worker，`claimed` 池化任务用 `task.available`/`task.claim` 领取；无任务自选方向；完整候选通过 `task.delegate(rule="review_fact")` 提交，不写 facts、无 `proposal_revision` 重提 |
| main 契约的 two exploration lanes | 旧稿用 helper_tasks/helper_results 和 goal 阶段 | main 内部维护目标/路线（续接会话 + 私有 workspace）；`research` 任务指派/池化给常驻 worker；`helper` 任务作有界探索；无系统 goal、无材料触发、无任务树 |
| verifier 契约的 sequential/reference/report | 旧稿写 review_feedback 后 set_status 晋升；review_feedback 共享给研究者 | verifier 冷启动只读绑定任务与正式 facts/glossary/sources；零错误零缺口时先写 facts/glossary 再 `task.reply accepted`；否则只回复报告。顺序核验、P1/P3/P5/P6/P3-chain、文本数学不变 |
| 撤销、出处版本与事实前提 | 用 recheck_tasks/recheck_reports 普通材料 | 统一为 `recheck` 任务；verifier 用通用 state 工具改事实状态，在任务结果与 `evidence_refs` 记录；无 recheck_reports；新证明仍需新 `review_fact` |
| 定义审核与项目词表 | glossary proposal + 事实通过后回流 | glossary 只存 accepted 定义；事实 definitions 通过后由 verifier 回流；独立定义与 `GLOSSARY.json` 种子经 `review_definition` 任务审核；无 proposal/pending |
| 私有工作笔记 | instance_private `local_memory` 状态材料 | 私有 `workspace.*` 文件，仅当前实例可读；常驻 worker 完成任务后回到自主循环并保留同一 workspace |
| 项目完成 | `goal` 阶段机 + `project_status`，goal.complete 回执 | 删除 goal 材料与阶段；main 只通过 `project_status` completion 引用覆盖原题的 active/verified facts 结项 |

任务类型固定为 `research`、`helper`、`review_fact`、`review_definition`、`recheck`；材料保留 7 个：`tasks`（编译生成）、`facts`、`glossary`、`global_memory`、`sources`、`project_status`、`user_messages`。`assignments`、`goal`、`helper_tasks`、`helper_results`、`recheck_tasks`、`recheck_reports`、`review_feedback`、`local_memory` 全部删除；全部由任务驱动，没有材料触发器与 watchers。

程序强制：任务类型/输入/结果合同、任务绑定与 `task.reply` 输出校验、`create_roles`、任务优先级/状态、引用条件（active/verified facts、active/accepted glossary）、facts/glossary 写权限（仅 verifier）、project_status completion 引用条件。角色负责：数学正确性、独立审核、报告充分性、符号覆盖、词表登记、依赖闭包、任务优先级与路线判断。框架没有数学证明器；审核通过后的科学结果仍取决于受控模型判断。

运行器只通过通用任务/状态和既有执行机制管理常驻与冷启动，不引入项目专用控制器。原项目的精确时钟、服务健康修复、文件目录、论文流水线和 `fact_gate` 没有装载；`paper_writer.md`、`human_report.md` 及原 `prompts/` 仅为归档。当前范围与限制以 [README.md](README.md) 和跨方案审计文档为准；`danus-live-verification.json` 是旧结构的实测存档，不是新任务模型的实机复验。
