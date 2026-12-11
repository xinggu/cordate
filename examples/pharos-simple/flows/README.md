# 默认科研轮次

main 按普通轮次续接自己的会话，worker 每轮以新会话读取最新分配和已保存状态。verifier 和 helper 由 `agents.yaml` 的共享触发规则启动，按角色配置处理绑定记录。在多路探索与核验阶段，独立研究员自主选题，其余猜想岗位由 `conjecture_tasks` 分工触发。阶段和允许参与的角色见 `states/goal.yaml`。
