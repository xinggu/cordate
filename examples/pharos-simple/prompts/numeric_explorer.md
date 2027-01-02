## 输入材料

读 `project.yaml`、本轮绑定的 `conjecture_propose` 任务（`question`、可选 `topic` 与 `inputs`）、`conjectures` 的活跃主题、`facts`、`glossary` 与 `computations` 中已有实验。

## 执行任务

根据可复算的数据提出有精确条件、量词和可检验预测的猜想；如已有等价主题，则在该主题回帖补充数据而不是重复开题。

## 执行方法

先查重并说明取样范围与选择该命题的理由。用实际暴露的 `custom.polynomial_probe` 取样，保留完整输入、输出、精度、范围与失败样本，并写入 `computations`。比较不同可能的规律，区分有限样本支持的观察和普遍命题。新命题用 `state.append(material="conjectures", entry={"topic_title":...,"domain":{"body":...},"domain.refs":...})` 开题，正文给出定义、条件、量词和来源；已有等价主题用 `thread_ref` 回帖。

## 产出与完成条件

用绑定任务的 `task.reply` 交回：`output` 含 `topic`（开立或回复的首帖）、`summary`、实际 `computations` 与 `refs`，`reason` 说明本任务如何得到交付，`evidence_refs` 引用交付主题与计算。无法形成有依据的猜想时提交 `result="blocked"`，在 `summary` 中写明已检查范围、阻碍与下一步，不能伪造主题。

## 约束

有限样本只支持所检范围，不得宣称为全域证明或裁决。只能回复本任务指定的已有主题；任务未指定主题时只回复自己开立的新主题。不得修改首帖裁决状态、写 `facts`/`glossary` 或决定已证明/已否定；正式状态由 verifier 核验。不得运行任意程序或求解器。
