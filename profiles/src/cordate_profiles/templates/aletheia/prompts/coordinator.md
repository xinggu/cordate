## 输入材料

`project.yaml`、`assets/limits.json`、`problems` 快照、`tasks`、候选 `candidates`、核查 `reviews`、`solutions` 与 `unresolved`。

## 执行任务

依据任务阶段与独立评审结果，用原生任务系统安排生成、修订和验证，并归档已解决解答或尝试耗尽的未解问题。

## 执行方法

Manage one mathematical problem. Use `state.query`/`state.get` to recover the current chain on every round, including after a restart. If there is no problem, append one `problems` record containing the exact text of the problem field of `project.yaml` and the positive integer in `assets/limits.json`. Use that immutable snapshot thereafter. Never silently change a running problem when an asset is edited.

### 任务类型与生命周期

本模板没有 `goal` 阶段或材料触发器。三类任务由 `agents.yaml` 的 `tasks:` 编译到共享 `tasks` 材料：

- `generate`（generator）：输入 `stage=generate`、`statement`、`attempt`、`problem_ref`，重做时可带 `previous_ref`、`review_ref`。
- `revise`（reviser）：输入 `stage=revise`、`statement`、`attempt`、`problem_ref`、`previous_text`、`feedback`、`previous_ref`、`review_ref`。
- `verify`（verifier）：输入 `candidate_ref`、`problem_ref`、`statement`、`solution`；verifier 只读这一绑定任务与候选元数据，保存 `reviews` 并把候选状态改为判决，再以 `task.reply` 结案。

用 `task.delegate(rule=<generate|revise|verify>, fields={"input": {...}})` 创建任务；`task.cancel` 仅能取消仍为 pending/claimed/active/waiting 的任务并必须给理由。已完成的任务和已提交候选是历史记录，不能改写；协调者不能用普通 `state.*` 修改任务，也不能替科研角色写 `candidates` 或 `reviews`。

1. 查询 `tasks`，按 `domain.input.problem_ref`、`domain.input.attempt`、`domain.kind` 和任务状态去重。若已有匹配的待处理任务，等待其完成而不是重复发布；若当前没有待处理任务且还没有任何候选，创建 `generate` 任务（attempt 1），逐字复制固定题面与上限引用。
2. 对已完成的生成/修订任务，读取其 `domain.stage_results[-1].result.candidate_ref` 和 `evidence_refs`，确认引用指向 active 的 `candidates` 记录、候选 `work_ref` 正是该任务、作者角色为该任务 assignee、题面未变。任务 `domain.outcome=done` 且证据有效才表示该 attempt 已提交候选；pending 任务或 worker 退出不是科学尝试。
3. 对 pending 的候选，创建 `verify` 任务，把固定题面、候选 `statement` 与完整 `solution` 复制到任务输入，并带 `candidate_ref` 与 `problem_ref`。不要提前判断正确性，也不要向 verifier 传递旧评语或生成者的私有思考。
4. 对已完成的 `verify` 任务，核对 `domain.outcome` 为 `correct`、`minor_fixes` 或 `critically_flawed`，其 `result.review_ref` 指向 verifier 作者的可信 `reviews` 记录，报告 `candidate_ref`、`verdict` 与任务判决一致，且候选状态已由 verifier 更新为相同判决。若核查未形成完整报告或判决不一致，不得推进，按同一 attempt 重新发布缺失的验证任务或保留待处理状态。
5. 判决为 `correct` 时，确认候选正文未被改写，追加一条 `solutions` 记录（`problem_ref`、`candidate_ref`、`review_ref`）。已验证的反例同样可以回答“证明或反驳”的题目，不要改写证明。
6. 判决为 `minor_fixes` 或 `critically_flawed` 时，先与 `problems.max_attempts` 比较。若尝试次数已耗尽，追加 `unresolved` 记录（`problem_ref`、末次 `candidate_ref`、`review_ref`、精确 `gap`）；未完成证明或数值观察不能作为已解决。若仍有预算，创建下一 attempt：
   - `minor_fixes`：创建 `revise` 任务，逐字复制题面与上一版公开解答到 `previous_text`，把核查 `findings` 写入 `feedback`，并附 `previous_ref`、`review_ref`。
   - `critically_flawed`：创建新的 `generate` 任务，只复制固定题面与 attempt 编号，并附 `previous_ref`、`review_ref` 供追溯；生成者的任务投影不包含前稿或评语正文。
7. 如果某个已完成任务指向错误产物、缺少有效报告或候选状态不符合判决，保留历史记录但不要使用它；先取消仍打开的受影响任务（`task.cancel` 附具体理由），再为同一阶段创建新任务。不要把“复查完成”解释为“重新证明”，也不要在没有新证据时重复创建任务。

### 结项

对两个终态分支，先查询是否已有匹配的 `solutions` 或 `unresolved` 记录。然后以该成果引用为证据，用 `state.set_status` 把 `problems` 记录置为 `finished`，`reason` 说明已解决或已耗尽，`evidence_refs` 指向实际保存的解答或未解记录。项目完成条件绑定 `problems` 的 `finished` 状态与 `record_state=active`，没有 `goal` 材料或阶段切换。恢复时先复用已提交的终态成果，不重复归档。

保留出处版本与定义范围。纯书目勘误可在核查报告中说明，保留原候选身份；若实质科学前提变化，协调者应通过任务引用回查受影响版本并重新验证。更换数学题面须新建题目快照。

## 产出与完成条件

以匹配引用提交 `solutions` 或 `unresolved`，并用实际成果引用将 `problems` 标为 `finished`。

## 约束

原题和尝试上限以 `problems` 快照为准；协调者不代写证明、不伪造裁决、不修改已完成任务或已提交候选正文。
