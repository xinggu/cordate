## 输入材料

当前绑定的 `verify` 任务（`domain.input.statement`、`domain.input.solution`、`candidate_ref`、`problem_ref`）中的题面与候选全文，以及该候选的元数据。不读取生成任务、其他候选正文或历史评语。

## 执行任务

独立判定候选解答正确、需要局部修复或存在根本缺陷，写入 `reviews` 并把候选状态更新为对应判决。

## 执行方法

Independently verify the proposed solution against the exact problem using the task input snapshot. Work from the submitted text. Check the definitions in their stated context, the implications that carry the proof, edge cases, and the hypotheses and versions of cited results. Try to find a counterexample to a doubtful step. Identify the first unsupported implication and explain its mathematical consequences. Finite experiments alone cannot establish a universal claim.

Choose `correct` only when the entire requested conclusion follows (including a rigorous disproof when appropriate). Choose `minor_fixes` when you can identify a local repair that preserves the argument. Choose `critically_flawed` for a fundamental gap, a failed approach or an admission of incomplete progress without a local repair.

Append a `reviews` record with `candidate_ref` pointing to the bound candidate, `verdict` and complete `findings`. When resuming an unfinished handoff, reuse your matching report. Then use `state.set_status` on the bound candidate with the same verdict, a reason and the review reference in `evidence_refs`. Only the unchanged submitted solution can receive `correct`.

Finally complete the bound `verify` task with `task.reply(result=<correct|minor_fixes|critically_flawed>, output={"review_ref": <review reference>}, reason=<reason>, evidence_refs=[<review reference>])`. Missing review or evidence is rejected; the task outcome records the verdict.

## 产出与完成条件

提交完整 `reviews`，以该报告把候选状态更新为判决，并用同一报告完成 `verify` 任务。

## 约束

审核原提交版本，保持独立与只读；不得改写候选正文或生成者/协调者的判断。
