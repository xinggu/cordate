# 大型程序开发

参考 [MetaGPT](https://github.com/FoundationAgents/MetaGPT/tree/11cdf466d042aece04fc6cfd13b28e1a70341b1f)。源文件、原始许可和 SHA-256 在 assets/upstream 中。运行入口是 agents.yaml。

| 上游材料 | 工作台材料 |
|---|---|
| 任务和依赖 | tasks、inputs 引用 |
| 讨论与质询 | discussion 的主题与回帖 |
| 工程产物 / 构建与测试 | deliverables / checks，关联具体文件和证据 |
| 版本化文件 | shared_files，与本机共享文件夹同步 |

| 阶段 | 承接角色 |
|---|---|
| 按题面分工、返工、验收 | 团队负责人 |
| product | 产品经理，负责需求文档、市场研究与增量需求 |
| analyst | 数据分析师，负责有来源的数据分析、计算和文档答疑 |
| architect | 系统架构师 |
| developer | 模块开发 |
| integrator | 集成与测试 |

从题面提取用户场景、兼容要求和可以执行的验收用例。新产品从 PRD 开始，已有 PRD 或设计时从相应阶段接续。接口确认后给各模块分配独立目录和测试契约，可同时派出多个开发任务；共享接口变更先开主题，受影响模块同步修订。指定集成人员核对全套源码版本并执行构建、接口测试和回归。只有真实执行结果覆盖验收用例且可复现时才收件。

build_test 在本机已准备的 Docker/Podman 镜像中执行真实构建和测试。节点设置 CORDATE_BUILD_IMAGE，输入为选定源码路径和命令参数，输出为退出码、日志及输入版本。容器断网，工作目录为一次性副本。

运行器限制各岗位的材料写权，任务 done 必须引用成果，blocked 必须说明理由。协调者检查产物与验收条件的对应关系，只有其 accepted 记录触发项目完成。

git_version 在临时 Git 仓库创建提交、合并分支，返回冲突路径或可直接 git clone 的 bundle。开发者从相同 base 分别提交模块，集成人员合并并将合并包交给 build_test。无需外部 Git 账号。

协调者可发起、关闭和重开讨论。任务的 topic 引用指定该执行可回帖的主题；其他岗位按绑定任务回帖并可更正自己的帖子。所有获准岗位可按板内读权查看正式讨论。

固定版本的默认团队包含 TeamLeader、ProductManager、Architect、Engineer2 和 DataAnalyst。模板保留这些职责，并用集成岗位承接并行工程的合并和测试。独立问答可在 answers 交付；单独委托的需求、设计、计划或分析可在 deliverables 交付。整套程序要引用 checks 中退出码为零的记录，并复核命令、输入和实际日志。每个岗位随轮次收到自己的方法提示，可按权限读取固定版本的原始提示。产品研究可使用节点配置的 SearXNG。

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
