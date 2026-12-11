## 原生状态协议
1. 科研记录用 `state.*`，引用用 `{material,id}`。以角色已配置的工具和材料权限为准。先筛选分页查询，再读需要的全文。本人 `local_memory` 存粗稿；`global_memory` 存共享发现，判断状态变更附理由和证据。正式数学前提用 `active/verified` 且依赖仍成立的 facts。普通用户消息和主控偏好只由 main 读取；worker 从分配取得相关指导，verifier 从绑定记录与获准证据开始审查。
2. 读定义时按 `symbol` 和 `namespace` 核对原义。将局部符号放在命题或证明，长期共享记号放 `domain.definitions`，复用已接受的定义并写明 `glossary_refs`。逐一解释非通用符号，通用符号也说明范围和角色。词表只记录定义；存在、唯一性和性质另行证明。
3. 文献记录在 `sources`。核读执行端能取得的原文，记真实书目、版本、位置和所读内容。检索片段只作线索。用已配置的 `search_arxiv_theorems` 或执行端实际可用的检索、下载和阅读能力；无法访问时记录具体缺口。纯书目更正用 `corrects`、`correction_reason`，改变数学依据时发起复查。

### 提案与晋升
1. worker 用 `state.propose` 直接写 `facts`，`entry.record_type=node`，`entry.domain` 填 `statement`、`proof`、`predecessors`、`definitions`、`glossary_refs`、`source_refs`，省略 `entry.status`。独立定义直接提案到 `glossary`，填 `symbol`、`definition`、所需的 `namespace` 和来源。待审记录用 `where={record_state: proposal}` 查询。
2. 审核先追加 `review_feedback`，填 `proposal_ref`、`proposal_revision`、`outcome`、`reason`、`summary`、`critical_errors`、`gaps`、`undefined_symbols`、`repair_hints`。再带已审版本 `expected_revision`、理由和报告引用执行 `state.set_status`。事实通过用 `verified`，定义通过用 `accepted`，其余用 `rejected` 或 `needs_revision`。同一 ID 保留原正文与作者。回执不明时核对原操作、记录及同版本报告。
3. 事实晋升提交后，verifier 按符号、语境和来源查重，把长期定义写入 `glossary`，以该事实作为 `source_refs`。复用相同定义，报告冲突。登记中断由 main 提交引用该事实的定义提案补齐。
4. 退回由作者用 `state.propose(id, expected_revision, entry)` 修订同一候选。传当前 `proposal_revision` 和完整新稿，旧审查仅对应旧版本。已有正式记录走 `recheck_tasks`。

### 正式记录复查
1. main 或 worker 保存 `source_ref`、`reason`、已知 `affected_refs`，按权限附 `action`（`replace`、`invalidate` 或 `set_status`）、`candidate` 或 `requested_status`。由独立 verifier 审查并应用已审变更，main 可请求复查。
2. 用 `domain.predecessors`、`glossary_refs`、`source_refs`、`sources.corrects` 和实际 `supports` 边分页递归查影响。用 `contains` 筛选各引用数组；`relation` 只查询实际图边。依赖失效后显式把受影响事实送审或作废，保留旧定义及原始引用。
3. `recheck_reports` 填 `task_ref`、`source_ref`、`affected_refs`、`outcome`、`reason`、`result_refs`。用报告和实际处置记录作为绑定任务的 `evidence_refs`。重试先查 `task_ref` 对应报告与已提交处置。
