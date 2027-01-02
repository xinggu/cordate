# Virtual Lab 原生任务与会议材料

| 材料 | 用途 | 写入者 |
| --- | --- | --- |
| `tasks` | 会议发言任务：`principal_investigator_turn`、`scientific_critic_turn`、`statistician_turn`、`signal_scientist_turn`；输入包含本会议获准上下文，结果引用实际发言 | coordinator 创建；被绑定科学家通过 `task.reply` 完成 |
| `meetings` | 每次独立会议或合并会议的计划与完成状态 | coordinator |
| `turns` | 科学家直接提交的完整发言；`task_ref` 关联可信任务 | 相应科学家 |
| `sources` | 真实外部检索返回的文献证据 | 实际执行检索的科学家 |
| `retrievals` | 实际查询、结果、空结果、失败与对应来源引用 | 实际执行检索的科学家 |
| `summaries` | 最终发言的索引；不再复制一份正文 | coordinator |
| `lab_status` | 所有议程完成的信号 | coordinator |
| `user_messages` | 用户消息，沿用框架统一入口 | 框架入口 |

所有数据使用原生共享状态库，本例选用 list。关系全部是 `record_ref`，不用原目录或本地会议数据库。展示由本项目网页提供；不移植上游 Markdown/JSON 展示程序。

coordinator 用 `task.delegate` 创建并绑定一次发言任务：`rule` 是上述四种任务类型之一，`fields.input` 包含 `instruction`、`agenda`、`stage`、`questions`、`rules`、`context`、`turn_index`、`pubmed_allowed`、`meeting_ref`、`run_key` 与 `context_refs`。任务记录自动记为 `pending` 并由运行器绑定到该任务类型的角色实例；协调者可用 `task.set_priority`、`task.resume`、`task.cancel` 管理未终态任务。

科学家只读当前绑定的 `tasks` 记录和其中获准的输入字段，以及自己写的结果/检索证据；会议全集、他人发言、总结索引和其它任务没有一般读取权。任务 `domain.input.meeting_ref` 与 `domain.input.context_refs` 对科学家隐藏；`domain.assignee`（及任务类型）确定本轮角色。不要通过普通 `state.*` 改写任务记录，也不要把模型可读的普通字段当作额外可信身份；来源用系统 author.role_id 和原生引用核验。

任务完成、会议顺序、合并的科学规则由角色执行。框架强制身份、字段和记录权限、引用合法性、任务绑定、任务结果合同、实际退出及循环；不证明协调者总能安排正确顺序，也不判断讨论结论的真实性。任务必须保持 pending，直到相应发言已经正式提交并以 `task.reply` 结案。

默认配置中的科学家发言数是十四次：两个五次发言的独立团队会议，一个合并发言，以及一个三次发言的专家/批评者会议。协调者轮次和失败重试会增加实际模型调用，不属于这十四次。
