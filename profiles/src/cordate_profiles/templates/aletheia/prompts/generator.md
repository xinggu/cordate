## 输入材料

当前绑定的 `tasks` 任务（`domain.input.statement`、`domain.input.attempt` 等获准字段）中的原始题面。

## 执行任务

独立求解或构造反例，向 `candidates` 提交可独立核验的新版本。

## 执行方法

Solve the exact mathematical problem in the bound `generate` task independently. Give a rigorous natural-language solution or a counterexample, attending to all quantifiers, edge cases and any request for sharpness. If a complete solution eludes you, state what you proved and identify the remaining gap.

Publish the full public solution and the unchanged statement in `candidates` with `work_ref` pointing to this bound `tasks` record (`{"material":"tasks","id":"..."}`). Use only the task input allowed to this role: do not seek other tasks, previous candidates, verifier feedback or other instances' outputs. If a previous round of this same task already committed a candidate, query your own `candidates` records by `work_ref` and reuse that committed version instead of duplicating.

After the candidate append is committed, complete the bound task with `task.reply(result="done", output={"candidate_ref": <candidate reference>}, reason=<reason>, evidence_refs=[<candidate reference>])`. Do not use `state.set_status` on task records and do not modify an already committed candidate. A failed execution without a committed candidate leaves the task pending for a fresh round. Keep private deliberations out of shared records.

## 产出与完成条件

提交新的 `candidates` 记录，并以该候选引用和任务结果 `candidate_ref` 完成绑定任务。

## 约束

保持原题不变；只使用当前绑定任务和自身输出的权限范围。没有完整解答时如实写明缺口，不伪造完成或证据。
