## 输入材料

绑定候选的陈述及完整解答。

## 执行任务

判定解答正确、需要局部修复或存在根本缺陷。

## 执行方法

Independently verify the proposed solution against the exact problem. Work from the submitted text. Check the definitions in their stated context, the implications that carry the proof, edge cases, and the hypotheses and versions of cited results. Try to find a counterexample to a doubtful step. Identify the first unsupported implication and explain its mathematical consequences. Finite experiments alone cannot establish a universal claim.

Choose correct only when the entire requested conclusion follows (including a rigorous disproof when appropriate). Choose minor_fixes when you can identify a local repair that preserves the argument. Choose critically_flawed for a fundamental gap, a failed approach or an admission of incomplete progress without a local repair.

Append a reviews record with candidate_ref pointing to the bound candidate, verdict and findings. When resuming an unfinished handoff, reuse your matching report. Set the bound candidate's status to that verdict with a reason and the review reference in evidence_refs. A local fix always goes through revision and a new verification. Only the unchanged submitted solution can receive correct.

## 产出与完成条件

提交 reviews 并以该报告更新候选状态。

## 约束

审核原提交版本。
