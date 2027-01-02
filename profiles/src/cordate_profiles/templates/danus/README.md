# Danus 科研配置

对照基准是原项目 [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c)，固定提交 `6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c`。原提示词、契约、技能、相关源码与 Apache-2.0 许可逐字归档，SHA-256 见 `assets/upstream/manifest.json`。运行稿保留原科学段落，替换存储、工具和交接方式；归档源码不执行。

本配置使用**新任务协作模型**：`tasks` 是唯一协作对象，状态材料只保存数据与沟通内容。没有由材料变化触发的智能体，没有 watcher、`assignments`、`goal` 阶段对象或任务树。目标与路线组合由 main 在续接会话和私有 workspace 中内部维护。

## 任务类型

`agents.yaml` 的顶层 `tasks:` 定义五种任务；任务材料 `tasks` 由框架编译生成，不手写 `states/tasks.yaml`。

| 类型 | 承办/派发 | 创建者 | 输入 → 结果 | 结论 |
| --- | --- | --- | --- | --- |
| `research` | worker，`assigned`，P2，可抢占；主控指派具体 worker/实例或留给常驻 worker 池 | main | 输入 `task`/`reason`/`refs`；结果 `summary`/`refs` | `done` / `blocked` → complete |
| `helper` | helper，`dedicated`，P2，不可抢占；有界一次性辅助 | main | 输入 `question`/`purpose`；结果 `body`/`evidence_status=unverified`/`refs` | `done` / `blocked` → complete |
| `review_fact` | verifier，`dedicated`，P1，不可抢占；每任务冷启动独立审核 | worker、main | 输入 `statement`/`proof`/`predecessors`/`definitions`/`glossary_refs`/`source_refs`/`intuition`；结果完整审核报告 | `accepted` / `needs_revision` / `rejected` |
| `review_definition` | verifier，`dedicated`，P1，不可抢占 | worker、main | 输入 `symbol`/`definition`/`namespace`/`source_refs`；结果完整审核报告 | `accepted` / `needs_revision` / `rejected` |
| `recheck` | verifier，`dedicated`，P1，不可抢占 | main、worker | 输入 `reason`/`source_ref`/`action`/`requested_status`/`affected_refs`；结果复查报告 | `done` / `blocked` → complete |

任务记录字段包括 `status`（`pending`/`waiting`/`suspended`/`completed`/`failed`/`cancelled`，`claimed`/`active` 派生）、`domain.kind`、`domain.stage`、`domain.stage_attempt`、`domain.priority`（P0–P3）、`domain.stage_results`、`domain.outcome`、`domain.assignee`、`domain.dispatch`、`domain.preemptible`、`domain.target`、`domain.input`、`domain.pins`。`task.reply(result=..., output=..., reason?, evidence_refs?)` 只提交当前任务的阶段结果，不写业务材料。

## 科研流程

1. **main 内部维护目标与路线。** main 续接自己的会话，读取固定题面、OPERATOR、普通用户消息、任务记录、正式事实与共享发现；在私有 workspace 中保存未完成架构思考。main 不写 facts/glossary，通过 `task.delegate` 创建 `research`、`helper`、`recheck`、`review_definition` 任务，并用 `task.set_priority`/`task.resume`/`task.cancel` 调整安排。任务平级、无父子树；任务完成不是项目完成。
2. **worker 常驻自主循环。** 每轮新会话，同一实例继续使用私有 workspace：先看是否有绑定任务；有则先完成并用 `task.reply` 交付，然后回到自主循环。`assigned` 的 `research` 任务由运行器绑定给符合条件的常驻 worker；若配置了 `claimed` 池化任务，未绑定的 worker 可用 `task.available` 查看、`task.claim` 领取并结束本轮，下一轮执行。没有任务时按原九类方法自选最有力方向继续研究。粗稿写入 workspace，发现、反例、死路写入 `global_memory`。
3. **候选通过审核任务提交。** worker 不调用 `state.propose`、不写 facts。完整候选通过 `task.delegate(rule="review_fact", fields={input:{statement,proof,predecessors,definitions,glossary_refs,source_refs,intuition}})` 创建平级审核任务；候选未通过前不得作为前提。独立定义通过 `review_definition` 任务提交。
4. **verifier 冷启动独立审核。** 每个 `review_fact` / `review_definition` / `recheck` 任务分配一个独立 verifier，新会话只读绑定任务与正式 `facts`/`glossary`/`sources`；不读题面、OPERATOR、用户消息、global_memory 或其他任务，不注入主控偏好。审核报告写入任务阶段结果。
5. **通过后如何入 facts。** 只有零 `critical_errors` 且零 `gaps` 时，verifier 先用通用 `state.append(material=facts)` 写入已验证事实，再用 `state.append(material=glossary)` 登记该事实的 `definitions`（`source_refs` 指向事实），最后调用 `task.reply(result="accepted", output=完整报告, evidence_refs=[事实引用...])`。`accepted` 的 route 要求真实已写入的证据。不通过时不写 facts/glossary，只 `task.reply(result="needs_revision"|"rejected", output=完整报告)`；worker 读报告后新建平级 `review_fact` 任务，不做同 ID `proposal_revision` 修订。
6. **复查与失效处理。** 已有事实、定义或出处发生实质变化时，main/worker 创建 `recheck` 任务。verifier 用通用 `state.set_status`/`state.invalidate` 标记 `needs_review` 或作废受影响事实，必要时写入新记录，并在任务结果与 `evidence_refs` 中交回实际处置。`done` 表示复查请求已处理，不表示后继已自动重新证明；新证明仍须走新的 `review_fact`。
7. **完成。** 只有全部目标由当前 active/verified 事实及有效依赖支持、且没有未完成的审核/复查任务时，main 才写 `project_status` 的 `completion` 记录并引用覆盖原题的 facts。系统没有 goal 阶段，也不再需要 goal.complete 回执；任务结束、执行退出与项目完成是三件事。论文写作、排版和对外发布未自动启用。

所有角色每轮必读上游通用词表；main 必读 `assets/project/GLOSSARY.json` 种子，非空时逐条查重并通过 `review_definition` 任务提交缺失定义，空 `{}` 合法。数学工作完全使用文本推理，所有角色和 helper 均禁止程序数学，包括小型检验。

## 状态材料（7 个）

| 材料 | 用途 | 说明 |
| --- | --- | --- |
| `tasks` | 唯一协作对象 | 由顶层 `tasks:` 编译生成；任务中心展示，输入/阶段结果/终态与优先级 |
| `facts` | 已验证事实图 | `initial_status: verified`，无 proposal；`verified`/`needs_review`，只有 verifier 可写 |
| `glossary` | 已接受项目词表 | 只存 `accepted` 词条；`needs_review`/作废由 verifier 处理，无 proposal |
| `global_memory` | 共享发现与指导 | `master_guidance`、`elaboration`、`macro_audit`、`verification` 等；不是事实，verifier 不读 |
| `sources` | 真实出处与勘误 | 书目、版本、位置、已读片段与 `corrects`；不触发智能体 |
| `project_status` | main 结项记录 | 只允许 main 提交 completion，`fact_refs` 引用 active/verified facts |
| `user_messages` | 框架用户消息邮箱 | 普通消息只向 main 注入 |

旧材料 `assignments`、`goal`、`helper_tasks`、`helper_results`、`recheck_tasks`、`recheck_reports`、`review_feedback`、`local_memory` 已移除。私有草稿使用实例私有 workspace 文件（`workspace.list/read/write`），不再是状态材料。

网页材料默认展示 `tasks`、`facts`、`global_memory`；任务也可通过「任务中心」查看，`tasks.domain.stage_results` 保存审核/复查/研究阶段结果，`domain.outcome` 保存终态结论。`glossary`、`sources`、`project_status`、`user_messages` 在网页材料列表中隐藏（`show_in_web: false` 或仅 main 读取）。

## 权限和工具

| 角色 | 主要读取 | 主要写入 | 工具 |
| --- | --- | --- | --- |
| main | tasks 全部、facts、glossary、sources、global_memory、project_status、user_messages | tasks append/update（管理未终局任务）、global_memory、sources、project_status | workspace.*、state.describe/get/query/append/set_status、task.delegate、task.set_priority、task.resume、task.cancel、custom.read_asset、search_arxiv_theorems |
| worker | tasks（本人创建或当前绑定）、facts、glossary、sources、global_memory、project_status | tasks（新建审核/复查任务、提交绑定任务结果）、global_memory 本人、sources | workspace.*、state.describe/get/query/append/set_status、task.delegate、task.available、task.claim、task.reply、custom.read_asset、search_arxiv_theorems |
| helper | 绑定 tasks、facts、glossary、sources、global_memory | 仅绑定任务结果 | state.describe/get/query、task.reply、custom.read_asset、search_arxiv_theorems |
| verifier | 绑定 tasks、facts、glossary、sources | 绑定任务结果、facts、glossary、sources | state.describe/get/query/append/set_status/replace/invalidate、task.reply、custom.read_asset、search_arxiv_theorems |

main 不写 facts/glossary，不拥有 `task.reply`；worker 对 facts/glossary 只读，无 `state.propose`；helper 无 `state.append`/`task.delegate`，不嵌套派发；verifier 无 workspace、不读 global_memory/题面/普通用户消息，冷启动独立审核。`characters/permission-limits.json` 给出角色的最大权限范围，角色授权是其子集。

## 工具与边界

全部科研状态使用统一 `state.*`，任务使用 `task.*`。没有 `deployment.extensions`，也没有项目专用控制器。`custom.read_asset` 仅读取配置允许的原文/资料，不提供任意文件访问。

- `tools/scripts/theorem_search.py`：真实请求 Matlas 外部数学检索；输入查询，输出真实服务结果，不写状态。未配置 `MATLAS_URL` 或请求失败明确返回错误，不能解释成没有定理。论文正文的下载与阅读复用执行端原生能力。
- 审核报告、辅助报告、复查报告都是对应任务记录的结果，不再有 `review_feedback`、`helper_results`、`recheck_reports` 材料。
- 任务失败与恢复边界：verifier 若在写入事实后、`task.reply` 前中断，恢复时应复用已写入事实并补齐任务回执，不重复写入；未完成 `task.reply` 不视为任务完成。`needs_revision`/`rejected` 任务不写 facts/glossary。常驻 worker 完成绑定任务后继续自主循环。

## 使用与验证

在框架根目录运行：

```bash
python scripts/bootstrap.py
.venv/bin/python -m pip install -e profiles
.venv/bin/python -m cordate init workspace/danus --template danus
.venv/bin/python -m cordate validate workspace/danus
.venv/bin/python -m cordate doctor workspace/danus
```

配置执行端认证并填写 `project.yaml` 与 `OPERATOR.md` 后即可运行。课题采用后的完整方案位于 `agent-profiles/<方案标识>/`，研究状态位于 `research-state/<方案标识>/`；不要把新 schema 直接覆盖旧运行数据库。新建课题继承新默认模板，旧课题按 [上游行为核对与迁移](../../docs/upstream-profile-fidelity.md) 显式处理。

默认有 7 个常驻 worker：`workers` 组 3 个 `high`，`workers_xhigh` 组 4 个 `xhigh`；主控 1 个且续接会话；verifier 通过 `verification` 组按任务冷启动，并绑定 `reviewer_models` 模型政策；helper 组 `max_concurrent: 2`。主控只允许在主节点执行。

`examples/danus/danus-live-verification.json` 是早期 v0.21 实测的归档证据，记录的是旧提案/反馈/目标阶段结构，不代表新任务模型已实机复验。新模板的验证命令与当前状态以仓库测试和文档为准；科学决定在测试中使用受控输入，不调用真实模型。

各岗位提示词与适配协议见 `prompts/native_*.md` 和 `assets/adapter/`；原 `prompts/main.md`、`worker.md`、`verifier.md`、`paper_writer.md`、`human_report.md` 与 `assets/upstream/` 保持逐字归档。
