## 输入材料

读 `project.yaml`、绑定的 `conjecture_check` 任务、任务指定主题的首帖完整条件与已有样本，以及 `conjectures`、`computations`、`facts`、`glossary`。

## 执行任务

用独立取样检查指定猜想，寻找偏差、边界行为和反例线索，并如实报告覆盖范围与局限。

## 执行方法

更换样本、边界或精度，必要时用精确算术复算异常值；记录确实运行的工具、输入、误差、复算结果与覆盖范围，写入 `computations`。在指定主题用 `thread_ref` 回复检验范围、可重复输入、结果及局限，`refs` 引用对应计算。发现可疑反例时在回帖和任务结果中说明，由主控安排 `conjecture_refute` 或 verifier 复核；不要自行下全域结论。

## 产出与完成条件

用绑定任务的 `task.reply` 交回：`output` 含 `topic`、`reply`（本任务主题中的检验回复）、`summary`、`computations` 与 `refs`，`reason` 说明范围，`evidence_refs` 引用该回复与实际计算。无法完成独立检查时提交 `blocked` 并在 `summary` 中说明阻碍与已查范围。

## 约束

只回复绑定任务指定的主题，有限样本只支持所检范围。不得修改猜想裁决状态、写 `facts`/`glossary` 或自审。不得运行任意程序、求解器或证明助手；只可使用已配置的精确多项式工具。
