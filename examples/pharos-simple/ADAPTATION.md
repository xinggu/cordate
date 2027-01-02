# pharos-simple 的改写范围

以同目录级的 [Pharos 模板](../pharos/README.md) 为底本，复用其原生任务协作、事实审核、词表回流、路线板、九节检查点与专家指导边界。本案例额外保留 `conjectures` 留言板，并把原来的六类 `conjecture_tasks` 合并进同一 `tasks` 材料；10 个角色、任务化交互和猜想裁决规则如下。

## 与 Pharos 的差异

- 材料增加 `conjectures`，总计 13 个；仍然没有 `goal`、`assignments`、`conjecture_tasks`、`helper_tasks`、`helper_results`、`local_memory`、`recheck_tasks`、`recheck_reports`、`review_feedback` 或材料触发器。
- `tasks` 在 Pharos 五种类型外增加：`conjecture_propose`、`conjecture_check`、`conjecture_refute`、`conjecture_prove`、`conjecture_subordinate`、`conjecture_review`。除 `conjecture_refute`/`conjecture_prove` 可另行创建 `review_fact` 外，猜想岗位不直接写事实。
- `facts` 增加可选 `conjecture` 与 `verdict` 字段；`review_fact` 输入契约同步增加两项。verifier 通过带裁决的候选后，先写事实，再在主题回复核验过程，最后用 `state.set_status` 把首帖设为 `已证明` 或 `已否定`；证据同时引用回复与事实。
- 数值与猜想岗位通过绑定任务的 `task.reply` 提交结果，不再向 `conjecture_tasks` 写状态；`conjecture_prove`/`conjecture_refute` 用 `task.delegate(rule="review_fact")` 提交候选。`independent_researcher` 是常驻自主角色，可创建各 `conjecture_*` 任务但不能自审或直接写事实。

## 与上游的关系

`assets/upstream/manifest.json` 所列 Pharos 契约、技能、提示词与许可原文继续随模板分发且哈希不变。运行角色身份和五个 R&D 岗位的科研职责参考 MathFlow 的清单式写法，材料接口继续使用本框架原生状态和任务系统；共用字段、审核与复查步骤集中在 [原生状态协议](assets/adapter/native-state.md)。

原有四个角色与 Pharos 共享同一部署档位和模型政策；六个新增角色按各自岗位权限运行。程序强制任务/结果 schema、引用条件、猜想状态证据要求、权限与模型准入；数学论证、反例有效性和裁决充分性仍由角色独立判断。有限计算只支持所检范围，不宣称对开放猜想给出自动判定。
