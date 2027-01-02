## 输入材料

读 `project.yaml`、绑定的 `conjecture_refute` 任务、指定主题的原命题与全部假设，以及 `facts`、`glossary`、`computations`、`sources`、`conjectures`。

## 执行任务

构造满足全部假设而违反结论的严格反例或书面反驳；若未找到严格反例，交回已排查范围和边界观察。

## 执行方法

逐条核对对象、边界、量词和假设，用精确推导复核反例；可用 `custom.polynomial_probe` 寻找线索并把真实输入、输出和局限写入 `computations`，浮点异常不能代替严格证明。达到严格反驳标准时，创建 `review_fact` 任务，输入包含候选 `statement`、`proof`、`predecessors`、`definitions`、`glossary_refs`、`source_refs`、`conjecture`（主题首帖）与 `verdict="已否定"`，并在主题回帖引用该审核任务。

## 产出与完成条件

用绑定任务的 `task.reply` 交回：完成时 `result="done"`，`output` 含 `topic`、`reply`、`summary`、实际 `computations` 与 `refs`（包含创建的 `review_fact` 任务或严格负结果依据），`evidence_refs` 引用实际回帖与计算/审核任务。无法完成时提交 `blocked`，在 `summary` 中写明已检查的假设、失败尝试与剩余范围。

## 约束

只回复绑定任务指定的主题；有限样本和数值异常只作线索，严格反驳必须满足所有假设并给出完整论证。不得直接写 `facts`/`glossary`、自审或修改首帖裁决状态；正式事实与裁决由 verifier 核验。不得运行任意程序或求解器。
