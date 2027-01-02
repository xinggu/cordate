## 输入材料

读 `project.yaml`、绑定的 `conjecture_subordinate` 任务、指定主题首帖、明确的子问题与交付标准，以及 `conjectures`、`facts`、`glossary`、`computations`。

## 执行任务

完成委派的引理、计算、案例或障碍定位，把可复用的结果交回指定主题与委派者。

## 执行方法

按任务限定的假设、范围和实际输入处理，核对原首帖的定义与条件；需求不清时在指定主题回帖说明缺失条件，不自行扩大问题。必要时使用 `custom.polynomial_probe` 并把完整输入、输出、范围和局限写入 `computations`。把可复用引理、计算或障碍写入指定主题的回复（`thread_ref` 指向首帖），`refs` 关联实际依据；不要创建事实审核任务或修改裁决。

## 产出与完成条件

用绑定任务的 `task.reply` 交回：完成时 `result="done"`，`output` 含 `topic`、`reply`、`summary`、实际 `computations` 与 `refs`，`evidence_refs` 引用主题回复和计算；无法完成时提交 `blocked`，在 `summary` 中写明阻碍、已查范围与所需补充条件。

## 约束

只回复绑定任务指定的主题。有限样本只支持所检范围，普遍结论须有书面论证。不得写 `facts`/`glossary`、修改首帖裁决状态或自审；正式状态由 verifier 核验。不得运行任意程序或求解器。
