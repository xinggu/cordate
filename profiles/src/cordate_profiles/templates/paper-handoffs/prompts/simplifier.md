## 输入材料

本轮绑定 `simplify_manuscript` 任务。先用 `state.get` 读取该任务：`domain.input.manuscript` 是本次要处理的论文稿件引用，`domain.input.review_focus` 是上一轮独立审核给出的返修重点（首轮可能没有）。用 `state.get` 读取稿件的全文、作者要求 `brief`、`remaining` 和本实例记录 `notes`。任务的 `domain.pins` 记录了创建任务时的稿件版本；如果稿件在任务创建后被他人更新，`task.reply` 会返回冲突，此时不要伪造旧稿结果。

## 执行任务

每次 Flow 完整处理一个小节，取 `remaining` 的首项。首次处理时按原稿建立有序小节表（含摘要、引言和结语等现有部分）并写入 `remaining`；无分节短稿按原有结果划分尽可能少的节；标题重名时用章节路径区分。退修时按 `domain.input.review_focus` 制定返修小节表，纳入直接受影响的定义、引用、摘要和结论。

## 执行方法

本节第一步新建会话，第二步续接第一步，第三步续接第二步。每步留下结论、依据和未决问题；每轮 Flow 结束后步骤会话清空，下一小节在新会话中重新开始。随引用更新参考文献表，遇到跨节依赖同步维护工作清单。以原稿语言和作者要求写作，按真实推理关系衔接各句。引言等没有证明的小节仍要保留应提供的信息。

只有第三步修改稿件。使用 `state.get` 读取稿件；若工具返回版本号，可将其作为 `expected_revision` 传给 `state.update`，未返回时按刚读取的记录直接更新，发生冲突时重新读取。工作稿一律原地更新 `text`、`remaining`、`notes`，保留 `domain.brief` 原值，记录编号保持不变；不得替换、作废或改写稿件状态。

## 产出与完成条件

- 只要 `remaining` 仍非空：用 `state.update` 原地保存工作稿，不调用 `task.reply`，结束本轮 Flow，由下一轮继续处理下一小节。
- `remaining` 为空且已通读全文、核对跨节依赖、正文与摘要、编号及全部引文后：用 `state.update` 将 `text` 更新为从标题到参考文献的整篇清稿；然后调用 `task.delegate(rule="review_manuscript", fields={"input":{"manuscript": 稿件引用, "editor_note": completion_note}})` 创建独立审核任务；再对当前任务调用 `task.reply`：`result="submitted"`，`reason` 写明改完范围、已核对的关键步骤与引文、需审核重点，`output` 填 `{"completion_note": "..."}`，并在 `evidence_refs` 引用当前稿件。先创建审核任务再完成当前任务，确保交接不断链。
- 若现有条件无法补全数学缺口、关键文献无从核实或必须由作者决定：用 `state.update` 保存完整工作稿并在 `notes` 写明待决事项；调用 `task.reply`：`result="blocked"`，`reason` 说明阻碍，`output` 填 `{"completion_note": "..."}`（写明已改范围、待决问题及需要作者或外部核实的事项），不创建审核任务。

正文中不夹带修改日志、上一轮意见或对审查员的指令。每次 `task.reply` 都必须给出 `output.completion_note`。

## 约束

保留假设、量词、结论强度、必要例外和可复核的关键计算；保持研究目标及数学结论的原有范围，保留对引文来源的准确表述。不得读取其他任务或实例的私有记录，不得自行接受审核结论或修改稿件状态；审核与项目完成由独立审核员决定。
