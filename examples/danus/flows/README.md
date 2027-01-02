# 默认科研轮次

main 使用 `single_round` 并续接自己的会话（`execution.session.action: resume`），在内部维护目标与路线；worker、helper、verifier 每轮使用新会话。worker 是常驻自主循环：有绑定任务先执行（`assigned` 的 `research` 任务由运行器绑定，`claimed` 池化任务用 `task.available`/`task.claim` 领取），没有任务时自选最有力方向研究；完成任务后 `task.reply` 并继续循环。helper 与 verifier 由各自任务触发/绑定，verifier 冷启动独立审核；没有由材料变化触发的智能体，也没有 goal 阶段机。

需要两阶段研究时可按框架普通 flows 配置改写角色执行模式；任务仍通过 `tasks` 材料与 `task.*` 工具交接。
