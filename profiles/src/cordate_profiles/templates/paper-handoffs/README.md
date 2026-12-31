# 数学论文简化 · 工单与交接卡

在科研工作台打开智能体配置库，从「数学论文简化 · 工单与交接卡」保存配置，再用该配置创建课题。一个课题处理一篇论文。绑定支持续接同一会话的执行端与实际模型后，打开课题的「列表 → manuscript」（配置编辑器中的显示名称为「论文稿件」），点击「提交记录」，粘贴含参考文献的 Markdown 或 LaTeX 全文。可填写作者要求。直接提交会创建一条 `draft` 稿件，值守规则 `new_manuscript` 随即开出一张 `simplify_manuscript` 工单。

| 工作 | 原生配置 |
| --- | --- |
| 新稿进入待办 | `workflow.watchers.new_manuscript`：稿件记录进入 `status: draft` 时开一张 `simplify_manuscript` 工单，`subject` 指向该记录并钉住当时的版本 |
| 按节寻找证明简化、核对出处、改写全文中的本节 | 简化员在一份当前稿件上跑三步 Flow，第二步和第三步续接本节会话。每轮处理 `remaining` 的首项，用 `state.update` 原地保存工作稿。简化员靠 Flow 循环逐节处理，直到提交结论；每轮结束后步骤会话清空，下一节在新会话中开始 |
| 整稿独立审核 | 简化员在第三步用 `task.reply` 提交 `submitted`，框架按 `on_result` 开出 `review_manuscript` 工单，并把交接理由写进新工单的 `domain.summary`。审核员新开会话，只读工单指向的清稿，作者要求及编辑备注不在其读取范围内 |
| 保留退修历史和最终交付 | 审核员用 `task.reply` 提交带依据的 `accepted`、`revise` 或 `author_input`。`revise` 自动开一张新的简化工单，`domain.summary` 带退修理由；`accepted` 满足编译出的结项条件，课题完成；`author_input` 停在结论上等待人工处理。简化员遇到无法补全的数学缺口或需作者决定的事项时，用 `task.reply` 提交 `blocked` 并写明理由，工单停在等待状态，不会空转。每张工单及其结论都留在工单材料里，可按工单记录和操作历史追溯 |

## 与 paper-simplification 的区别

- 稿件不再承载路由字段。`states/manuscript.yaml` 只有 `draft` 和 `archived` 两个状态，没有 `stage`；谁在处理、交给谁、结论是什么都记在工单上。
- 不写 `triggers` 和 `project.completion`。`agents.yaml` 只写 `workflow`，加载时编译成工单材料、派工触发规则、承办角色的工单读写权限和结项条件。
- 不手工送审。简化员不再调用 `task.delegate`，审核员也不再改写稿件状态；结论只通过 `task.reply` 提交，后续流转由 `on_result` 决定。
- 工作稿原地更新。简化员用 `state.update` 保存工作稿，记录编号不变；`state.replace` 会作废工单 `subject` 指向的记录，本工单将无法结案。
- 权限范围用 `records: subject` 取代 `bound_record`：角色只能访问本轮工单 `domain.subject` 指向的那条稿件记录；工单本身仍按 `bound_record` 读取。
- 承办角色不设 `loop.max_cycles`：同一实例按 Flow 循环处理各小节，提交结论后由触发结案收尾。Flow 的前两步只读，第三步才写入稿件与工单。

需要作者决定时，审核员提交 `author_input`，工单停在该结论，稿件全文和现有记录保持不变。作者确认后，向稿件材料追加一条附新说明的 `draft` 记录，值守规则会再开一张简化工单；也可以由有工单材料追加权限的角色用 `task.delegate` 手工开单。对仍然匹配的 `draft` 记录做原地更新不会重复开单。

`searxng_search` 从节点配置的 `SEARXNG_URL` 收集候选文献；`read_arxiv` 从 arXiv HTML 读取可定位的原文片段。两者只做框架状态接口无法完成的外部访问，依赖网络及 `tools/requirements.txt` 中的 Python 库。搜索片段只用于发现候选来源。出处、版本、引文适用性和数学正确性由研究角色核查，结论须写明依据。

改编自同一工作区的网页配置案例「数学短论文-逐节简化与独立审查」，与 `examples/paper-simplification` 共用同一套三步分节方法、提示词要求和外部工具；区别只在交接方式：路由与结论记在工单上，稿件只保留科研内容与编辑状态。
