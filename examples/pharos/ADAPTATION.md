# Pharos：原项目行为与原生配置映射

基准是原项目固定提交 `aa0b72e4a7211311a3156ef7d993cd3be9f57445`，不是本框架的旧配置。原文清单在 `assets/upstream/manifest.json`，补存同一提交的 `pharos/core/factgraph.py` 与 `pharos/gateway/server.py`，用于核对接受后词表合并、审核入口和共享反馈。归档原文、manifest 与许可证均未改动；运行稿在 `prompts/native_*.md` 与 `assets/adapter/`。

## 当前迁移状态

Pharos 现已使用原生任务协作模型：材料 19 → **12**，材料触发器 4 → **0**，无 `goal` 阶段。`tasks` 统一承载研究分配、辅助探索、事实/定义审核和复查；`facts` 只存 active/verified 正式事实，`glossary` 只存 accepted 定义，`review_feedback`/`helper_results`/`recheck_reports` 等报告保存在对应任务阶段结果中。以下是原项目到现配置的映射。

| 原项目证据 | 旧适配问题 | 当前原生实现 |
| --- | --- | --- |
| `core/factgraph.py: add → _merge_glossary` | 旧版 facts.definitions 未形成共享词表闭环 | `review_fact` 通过后 verifier 先用 `state.append` 写事实，再把长期 `definitions` 写入 `glossary`，`source_refs` 指向该事实；事实写入中断或词表缺项由 main 的恢复检查经 `review_definition`/`recheck` 补齐 |
| `gateway/server.py` 提交与审核入口 | 旧版 proposals 包装与权限混用 | worker 创建平铺的 `review_fact` 任务；verifier 只读绑定任务、正式前提、词表和出处，通过后普通 `state.append` 写入，无需 `state.propose` 或 `review_feedback` |
| worker 契约的 adaptive control loop | 旧运行稿过短，后恢复科学段落但保留提案状态 | `prompts/native_worker.md` 保留原科学方法、深度要求、失败诊断与符号纪律，把 `local_memory` 改为私有 workspace、`state.propose` 改为 `review_fact` 任务、`assignments` 改为绑定 `research` 任务 |
| main 契约的 two exploration lanes | 辅助探索曾丢失或弱化 | `helper` 任务绑定独立 helper，返回 `unverified` 报告；`research` 任务承载证据生产；main 不提交新事实，只维护路线、检查点与任务分配 |
| verifier 契约的 sequential/reference/report | 仅留短摘要与旧写入路径 | `prompts/native_verifier.md` 保留顺序验证、上下文定义、严格零错误/零缺口规则；`review_fact` 通过时 verifier 先写事实/词表再 `task.reply(accepted, output=完整报告, evidence_refs=实际写入记录)`；失败者不写图 |
| 撤销、出处版本与事实前提 | 旧检查依赖当前标签或隐藏级联 | `recheck` 任务让 verifier 显式处置 `set_status`/`invalidate`/`replace`，核对完整引用闭包，在任务结果报告 `outcome/report/affected_refs/result_refs`；没有后台自动科学级联 |
| 固定目标与任务协调 | 旧 goal 阶段、assignments/helper/recheck 队列、触发器分散 | 无 `goal` 与材料触发器；目标、路线和阶段判断由 main 在续接会话、`route_board`、`checkpoints` 与任务中维护；运行器按任务类型/优先级/派发策略调度 |

## 材料收敛

保留 12 个材料：`tasks`、`facts`、`glossary`、`global_memory`、`route_board`、`checkpoints`、`expert_guidance`、`computations`、`worker_reports`、`sources`、`project_status`、`user_messages`。

删除：`assignments`（并入 `tasks` 的 `research`）、`helper_tasks`/`helper_results`（并入 `helper` 任务结果）、`recheck_tasks`/`recheck_reports`（并入 `recheck` 任务结果）、`review_feedback`（并入 `review_*` 任务结果）、`local_memory`（改为实例私有 workspace）、`goal`（main 内部目标与检查点）。

## 科学保真与差异

`prompts/main.md`、`worker.md`、`verifier.md` 等上游原文与 `assets/upstream/**` 逐字保留，归档源码不执行。运行稿保留九节检查点、路线组合、专家原话/摘要、禁用出处、独立输入边界、逐步证明核查、反例与文献迁移等科学段落；旧工具名、文件目录、触发器和状态动作替换为本框架接口。

状态层现在强制可信作者、任务绑定与阶段结果 schema、证据必须来自实际写入、引用条件、状态/版本和权限；不保证证明在数学上正确、不保证不自审、不保证报告科学充分或所有依赖都及时复查。`custom.polynomial_probe` 仅提供精确有理多项式展开、点值和有限整数网格，不是任意程序或完整上游 compute。没有移植上游数据库、时钟服务、进程管理和论文排版流水线。

原有 4 个角色（main/worker/verifier/helper）和 7 个常驻 worker 的思考档位（3 个 `xhigh`、4 个 `max`）保留；main 续接自己的会话，其余角色新会话。审核者不接收总课题、主控偏好或普通用户消息；main 改派前读取最新 `worker_reports`，worker 只读自己的报告与绑定任务。`pharos-simple` 复用本配置并扩展猜想留言板和六个猜想任务类型。
