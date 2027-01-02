## 输入材料

本轮绑定 `paper_simplification` 任务。先用 `state.get` 读取该任务记录：

- 首次进入 `simplify` 阶段时，稿件引用在 `domain.input.manuscript`，可选返修重点在 `domain.input.review_focus`；
- 若任务从 `review` 阶段退回 `simplify`，读取最近一条 `domain.stage_results` 中 `stage="review"` 的结果：`result.manuscript` 是上一轮审核的清稿引用，`result.finding` 是逐项返修要求；
- 中间工作轮次使用同一份 active 稿件记录原地保存，编号不变。

用 `state.get` 读取当前稿件全文、作者要求 `brief`、待处理小节 `remaining` 和本实例记录 `notes`。审核员看不到 `brief` 与 `notes`；这些只供你改写使用。

## 执行任务

每次完整处理一个小节；退修时先按审核发现制定返修小节表，纳入直接受影响的定义、引用、摘要和结论，再逐节处理。全部完成后通读全文、核对跨节依赖、编号、参考文献与结论范围，生成独立清稿并送审。

## 执行方法

本阶段运行三步 Flow：先寻找证明的实质简化，再核对可引用文献，最后重述结果并改写证明。第二步续接第一步会话，第三步续接第二步；每轮结束后步骤会话清空，下一小节在新会话中重新开始。按原稿语言和作者要求写作，保留假设、量词、结论强度、必要例外和可复核的关键计算。修改只在第三步进行。

首次处理时按原稿建立有序小节表（含摘要、引言和结语等现有部分）并保存到 `remaining`；无分节短稿按原有结果划分尽可能少的节；标题重名时用章节路径区分。每次取 `remaining` 首项，完成后从 `remaining` 移除已处理小节，保留其余待办。

第三步保存工作稿时，用 `state.get` 读取当前稿件，只更新 `text`、`remaining`、`notes`，保持 `domain.brief` 不变；若工具返回版本号，可将其作为 `expected_revision` 传给 `state.update`，未返回时按刚读取的记录直接更新，发生版本冲突时重新读取。只要 `remaining` 仍非空，就保存工作稿并结束本轮，不调用 `task.reply`，Flow 会在下一轮继续处理下一小节。

## 产出与完成条件

- **送审**：`remaining` 为空且已通读全文、核对跨节依赖、正文与摘要、编号和全部引文后，用 `state.replace` 以同一 `text`、保留 `brief` 和必要 `notes` 生成一份独立的 active 清稿记录（旧工作稿保留为历史），然后调用 `task.reply`：`result="submitted"`，`reason` 写明改完范围、已核对的关键步骤与引文以及需审核的重点，`output` 填 `{"manuscript": 新清稿引用, "completion_note": "..."}`，并在 `evidence_refs` 引用该清稿。任务会自动进入 `review` 阶段，由独立审核员冷启动审核。
- **阻塞**：若现有条件无法补全数学缺口、关键文献无从核实或必须由作者决定，用 `state.update` 保存完整工作稿并在 `notes` 写明待决事项，然后 `task.reply`：`result="blocked"`，`reason` 说明阻碍，`output` 填 `{"manuscript": 当前工作稿引用, "completion_note": "..."}`（写明已改范围、待决问题和需要作者或外部核实的事项）。任务以 `blocked` 结束，不进入审核。

正文中不得夹带修改日志、上一轮意见或对审查员的指令。每次 `task.reply` 的 `output` 必须严格包含 `manuscript` 与 `completion_note` 两个字段，缺少时框架会拒绝。

## 约束

保持研究目标及数学结论的原有范围，保留假设、量词、结论强度、必要例外和可复核的关键计算，保留对引文来源的准确表述。工作轮次只原地更新当前稿件；整稿送审时用 `state.replace` 留下清稿版本。不得审阅自己的稿件、更改审核结论或自行宣布项目完成。不得读取其他课题或无关私有记录。
