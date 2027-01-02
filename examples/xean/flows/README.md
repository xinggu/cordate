# Xean 采用角色任务链

本案例的研究者、协调者和不同检查者具有不同权限，使用原生 `tasks` 任务协作模型连接；不把不同身份硬塞进同一实例的 flow。`coordinator` 通过 `task.delegate` 创建 `exploration`、`review_*` 和 `blind_review` 任务；`blind_review` 在同一个绑定任务内依次运行 `statement`、`proof`、`reconstruction` 三个阶段。盲证明由独立 `proof` 角色的全新会话执行，只通过字段 ACL 读取冻结题面、完成标准和 `statement` 阶段的 `targets`/`premises`。无专用调度代码，也不使用 `goal` 材料或材料触发器。
