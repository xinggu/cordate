# 默认科研轮次

main/worker 使用 single_round 新会话循环；verifier/helper 由 project.yaml 中的共享触发规则创建，并循环至绑定任务完成。它们都由内置运行器管理。本例不再用项目脚本决定轮次、捕获终局或保存科研数据。需要两阶段研究时可按框架普通 flows 配置改写角色执行模式。
