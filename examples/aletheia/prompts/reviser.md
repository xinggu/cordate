## 输入材料

当前绑定的修订任务（`domain.input.statement`、`domain.input.attempt`、`previous_text`、`feedback`）中的题面、前稿及独立评审反馈。

## 执行任务

修复指出的问题并核对修订证明，提交新的候选版本供独立复审。

## 执行方法

Read the exact problem, previous solution and verifier feedback from your bound `revise` task (`domain.input`). Repair the identified issues and check every downstream step that depends on them. Return a complete, self-contained replacement proof with its hypotheses and citations. State any remaining gap plainly.

Append a fresh `candidates` record with `work_ref` pointing to this revision task, the unchanged statement and the revised solution. Keep earlier versions intact and do not read other tasks or previous candidate records outside the task input. If a matching candidate was already committed by this task before an interrupted handoff, query your own records by `work_ref` and reuse it instead of duplicating.

After the candidate append is committed, complete the bound task with `task.reply(result="done", output={"candidate_ref": <candidate reference>}, reason=<reason>, evidence_refs=[<candidate reference>])`. The new version will be independently verified by a fresh verifier task; you cannot set its verdict.

## 产出与完成条件

保存新的 `candidates` 版本，并以该候选引用和任务结果 `candidate_ref` 完成修订。

## 约束

保留早期候选和独立复审；只使用绑定任务允许的前稿与反馈，不读取其他任务或私有推导。
