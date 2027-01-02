# 任务中心与资格派发 / Task Center and Eligibility Dispatch

[简体中文](#简体中文) · [English](#english)

## 简体中文

任务中心是现有科研状态之上的一层**只读统一投影**：对已迁移模板，它把顶层 `tasks:` 编译出的共享 `tasks` 记录直接投影为扁平任务（不要求触发事件）；对未迁移模板和旧 `workflow`，它把任务材料记录、触发发生项、名额、认领、执行回执和审核结论汇总成普通用户可理解的任务视图。它不新建任务表、队列或调度器。

### 什么会出现在任务中心

任务中心以一个共享材料记录对应一项顶层任务。对使用触发器或旧 `workflow` 的任务材料，一个源记录可以触发多条规则、多个角色名额或多个审核轮次，它们都归在同一项任务下：

- 触发事件来自 `control/trigger_events/*`，其 `source` 指向任务材料记录；
- 每个触发事件下的 `roles` 是全网名额，按 `role:index` 形成席位（seat）；
- 席位关联 `control/claims/*`、`control/executions/*` 与本机 `instances`/`executions` 的只读摘要；
- 审核结论与结果来自 `event.resolution`、`event.results` 以及源记录的状态和状态说明；
- 只投影当前主体有读权限的共享记录与字段；不返回提示词、执行配置、工具绑定、会话标识、宿主凭证或执行令牌。

外部任务台（`/external/tasks/`、`/api/external/v1`）是独立的协作接口，不在当前任务中心列表中混入。

### 统一状态

任务中心把不同模板的原始状态归一为以下状态。未配置可识别结果映射时不会把普通 `done` 猜成“已验收”：

| 状态码 | 界面标签 | 含义 |
| --- | --- | --- |
| `pending` | 待处理 | 任务已成立，尚无已确认的承接/执行 |
| `active` | 进行中 | 已有活跃认领、执行授权或运行中的实例 |
| `waiting` | 等待中 | 等待反馈、讨论答复或其他运行条件，当前没有模型在执行 |
| `needs_attention` | 需关注 | 启动受阻、执行状态 `unknown`、被退回、失败等 |
| `completed` | 已完成 | 材料状态或审核结论明确完成；`outcome` 区分 `accepted`/`done` 等 |
| `cancelled` | 已取消 | 记录被作废、触发被替代或任务被正式撤回 |
| `unknown` | 状态待确认 | 证据不足或结果未被配置识别，不做猜测 |

`event.closed` 只表示席位执行结束并释放，不等于成功。独立席位的结果保存在 `event.results`，不会自动改写源记录状态；因此任务视图会同时检查席位结果和源记录状态。

### 任务字段：资格与派发模式

使用触发器或旧 `workflow` 的任务材料可以在 `domain_fields` 中声明以下可选字段；不声明时按“不限资格、主动触发、认领数不限”处理，行为不变。顶层 `tasks:` 的扁平任务另有自己的 `dispatch`/`assignee`/`priority` 合同，见下文「任务契约视图（tasks）」：

| 字段 | 类型 | 语义 |
| --- | --- | --- |
| `required_capabilities` | 字符串数组 | 候选实例组必须**全部具备**这些操作员声明的能力标签 |
| `allowed_roles` | 字符串数组 | 候选角色必须在其中；还会与触发规则的角色名额取交集 |
| `allowed_models` | 字符串数组 | 解析后的实际模型必须精确匹配其中一项 |
| `allowed_executors` | 字符串数组 | 执行端标识或类型必须匹配其中一项（例如 `pi`、`codex`、`host`） |
| `dispatch_mode` | `active_trigger` / `passive_claim` | 派发模式；缺省为 `active_trigger` |
| `max_claims` | 非负整数 | 同一任务**同时有效**的认领上限，跨该任务全部匹配触发事件、角色和席位统计；省略表示除开放席位外没有额外上限；`0` 表示该任务不可被动认领 |

`max_claims` 的补充约定：

- 它是“同时有效认领数”上限，不是整个生命周期的累计认领次数。未终局任务释放 claim 后名额回到池中，可再次被认领。
- 状态材料的整数字段不接受 `null`。要表示不设额外上限，请省略该字段；资格预览与 requirements 解析时 `None` 也按“不设额外上限”处理。
- 负数、布尔值或非整数会按 `invalid_task_requirements` fail closed。
- 触发规则 `triggers.<rule>.roles: {role: N}` 中的 `N` 是一次发生项该角色的席位数。每个席位同时只能有一个 live claim；同一任务可以匹配多条触发规则和多个角色，开放席位总数构成并发认领的可能数。有效并发认领上限 = min(开放席位数, `max_claims`)；省略 `max_claims` 时仅受开放席位数限制。

旧式触发任务材料的示例（顶层 `tasks:` 的任务材料由 `agents.yaml` 编译生成，不手写下列字段）：

```yaml
kind: list
initial_status: pending
status_values: [pending, done, cancelled]
domain_fields:
  title: {type: string, required: true, description: 任务标题}
  goal: {type: string, description: 任务目标与验收标准}
  required_capabilities:
    type: array
    items: string
    description: 承接实例必须全部具备的能力标签
  allowed_roles: {type: array, items: string, description: 允许承接的角色}
  allowed_models: {type: array, items: string, description: 允许使用的模型}
  allowed_executors: {type: array, items: string, description: 允许的执行端}
  dispatch_mode: {type: string, enum: [active_trigger, passive_claim], description: 派发模式}
  max_claims:
    type: integer
    minimum: 0
    description: 同一任务同时有效认领上限
```

任务记录的业务字段示例（`task.delegate` 的 `fields` 或 Coordinator `dispatch_task` 的 `fields`）：

```yaml
title: 核对三条引文
dispatch_mode: passive_claim
max_claims: 2
```

### Workflow 任务契约视图

项目在 `agents.yaml` 配置 `workflow` 后，每张工单记录仍作为一项任务投影（`kind` 为 `task` 或按工单类型判定的 `review`）；任务列表项与详情在原有字段之外带有 `workflow` 对象（未配置 `workflow` 时省略）。列表响应顶层另带 `workflow` 汇总，包含 `material`、`material_label`、`tasks`（各工单类型的契约元数据与计数）和 `watchers`。

每个任务视图的 `workflow` 包含：

| 字段 | 形状 | 说明 |
| --- | --- | --- |
| `title` | 字符串 | 工单类型的自定义标题；未声明时回退为工单类型标识 |
| `description` | 字符串或 `null` | 工单类型说明；未声明时为 `null` |
| `guide` | 字符串或 `null` | 配置者填写的用户 Guide；未声明时为 `null`，只作展示，不参与调度 |
| `input_schema` | 数组 | 输入字段契约，每项 `{name, type, required, description, enum, pin}`；未声明时为 `[]` |
| `output_schema` | 数组 | 输出字段契约，每项结构同上；未声明时为 `[]` |
| `input` | 对象 | 该工单实际的 `domain.input`，按调用者可读字段投影；未写入时为 `{}` |
| `output` | 对象 | 该工单实际的 `domain.output`，只在绑定执行通过 `task.reply` 提交结论后出现；未写入时为 `{}` |
| `routes` | 数组 | 有序路由列表，每项 `{outcome, target, map}`。`target` 是下一工单类型、`finish` 或 `wait`；`map` 是「目标输入字段 → 来源路径」映射，如 `{"editor_note": "output.completion_note"}` |
| `input_pins` | 数组 | `domain.pins` 的投影，每项 `{field, material, record_id, pinned_revision, current_revision, record_state, stale, readable}` |

补充约定：

- `routes` 保留 `on_result` 的声明顺序；扁平的 `on_result` 字段仍以 `{outcome: target}` 提供（对象路由取其 `task`）。`workflow` 还保留 `ticket_kind`、`outcomes`、`assignee`、`claim`、`subject`（含 `pinned_revision` / `current_revision` / `stale`）、`parent`、`outcome_route`、`next_kind` 以及链位置 `chain_step`、`is_latest_in_chain` 等投影字段。
- `input_pins[].pinned_revision` 是创建工单时记录的钉住版本，`current_revision` 是被钉住记录的当前版本。工单未终结且记录版本已变化或已作废时 `stale` 为 `true`；已终态工单的钉住项不标 stale。调用者无权读取被钉住记录时，`readable` 为 `false`，不泄露其标题或内容，`current_revision` 与 `record_state` 为 `null`，且不推断 `stale`。
- 列表响应顶层的 `workflow.tasks[]` 也包含 `title`、`description`、`guide`、`input_schema`、`output_schema`、`routes`，以及 `outcomes`、`on_result`、`assignee`、`subject`、`claim`、`max_claims` 与各状态计数；`watchers[]` 列出值守规则。

### 任务契约视图（tasks）

项目在 `agents.yaml` 配置顶层 `tasks` 后，该契约材料（默认 `tasks`）下的共享记录**直接作为顶层任务出现，不要求存在 `trigger_events`**；一条记录就是一项扁平任务，不按 `parent` / `children` 分组，也不返回 `workflow` / `workflow_chain`。旧 `workflow` 与原生 trigger 的投影语义保持不变。

Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、三套团队模板与两个论文模板都通过这个视图展示 `tasks`；其任务类型、阶段、`stage_results`、`priority_history` 与 `task_type` 元数据由各自 `agents.yaml` 的 `tasks:` 提供。

列表项与详情在原有通用字段之外带有 `projection: "task_contract"`，并返回：

| 字段 | 说明 |
| --- | --- |
| `type_id` / `type_title` / `type_description` | 任务类型及显示名；`kind` 保留粗粒度的 `task` / `review` 兼容值 |
| `lifecycle_status` / `lifecycle_status_raw` / `normalized_status` | 系统生命周期投影。记录存储 `pending / waiting / suspended / completed / failed / cancelled`；存在 live claim 或执行时显示为 `active`（未运行认领可显示 `pending` / `active`）。`normalized_status` 继续供旧摘要与筛选使用 |
| `stage` | 当前业务阶段：`id`、`title`、`index`、`total`、`known`；详情另含当前阶段 `result_schema`、`routes`、`assignee`、`dispatch` 与 `attempt` |
| `priority` / `priority_label` / `priority_rank` | 当前优先级 `P0`–`P3`（P0 最高） |
| `outcome` / `outcome_label` | 完成时的最终业务结论；进行中时为空 |
| `dispatch`、`assignee`、`roles` | 当前派发方式（`dedicated` / `assigned` / `claimed`）、当前承接角色及关联角色 |
| `stage_results` | 仅详情：追加式阶段结果历史，每项含阶段、attempt、outcome、result、reason、evidence_refs、actor 与实际 `transition` |
| `priority_history` | 仅详情：优先级变更历史 `{from, to, reason, at}` |
| `task_type` | 仅详情：任务类型、阶段顺序、各阶段结果契约与去向、最终结论定义 |
| `evidence_refs`、`waiting_reason`、`input`、`claim`、`transfer` | 仅详情：证据引用的 ACL 投影（不可读目标不泄露标题/版本/stale）、等待原因、输入投影、当前认领摘要与最近转交信息 |

列表响应顶层另带 `task_contract` 汇总（材料、任务类型、阶段、优先级定义与计数），与旧 `workflow` 汇总互不覆盖。筛选与分面支持 `task_type`、`stage`、`priority`；`status` 继续按 `normalized_status` 过滤。

任务中心仍是只读投影：当前阶段结果与去向按 ACL 展示，配置中的 `routes` 只是业务去向说明，不会被投影成可执行的写入动作。

### 能力标签（由操作员配置声明）

能力标签只能由操作员或共同配置发布者声明，模型输出、任务记录或模型自述都不能作为能力证明。角色可以给出默认/上限，实例组可以在本机部署层收窄：

```yaml
# characters/designer.yaml
name: UI 设计者
capabilities: [ui_design, frontend]

# agents.yaml
deployment:
  instance_groups:
    ui_workers:
      character: designer
      count: 2
      model: YOUR_UI_MODEL
      capabilities: [ui_design]
```

- 角色 `capabilities` 属于共同配置；实例组 `capabilities` 属于本机部署。
- 实例组省略 `capabilities` 时继承角色；显式写 `[]` 表示没有标签。
- 角色声明了 `capabilities` 时，实例组只能是其子集，不能添加角色没有的标签。
- 标签是非空、可打印、长度不超过 64 的字符串，不允许重复。

### 资格如何生效

1. **任务中心与资格预览**：根据当前配置、实例组有效能力和本机活跃实例，给出 `available`（可承接）、`busy`（有合格组但当前均无容量）、`none`（无合格组）或 `unknown`（无法判定）。`unknown` 不会显示成 0 人。
2. **运行器承接**：对 `active_trigger` 任务，`Runtime.reconcile()` 为待处理触发事件创建绑定候选实例前，读取源记录的资格字段；仅合格实例组会生成候选。没有资格限制的旧任务保持原有行为。`dispatch_mode: passive_claim` 的任务不在该自动绑定路径中：`count` 可认领组由未绑定常驻实例主动认领；可认领的 `max_concurrent` 组由运行器按容量创建**未绑定**认领工作实例，再由这些实例调用 claim 工具，见下文。
3. **执行前复核**：`Runtime.prepare_execution()` 在占用预算、槽位和共享准入之前，再按当前配置和步骤级解析结果复核资格；不匹配时返回 `eligibility_denied`，不留下执行授权。对 `max_concurrent` 组的未绑定轮次，仅当该组有效 `claimable` 且两个 claim 工具都已显式启用时才允许运行；否则返回 `trigger_required`。
4. **不扩权**：`allowed_models` 不能越过角色 `model_policy`；`allowed_roles` 不能越过触发名额、放置策略或读权限；能力标签不授予任何材料、工具或模型权限。

对 `passive_claim` 任务，任务中心与资格预览按以下规则判定各实例组：

- **非 claimable 组**：一律 `matched=False`，并给出原因 `claim_not_enabled`（参数 `{"group": group_id}`）；能力、模型和执行端的解析信息仍保留在候选中。
- **claimable 的 `count` 常驻组**：要求至少一个可用且未绑定任务的常驻实例（`status` 为 `idle` 或 `prepared`，且无 `task_ref`/`trigger`/`close_mode`；允许有 `current_execution`，因为执行中的未绑定轮次正是调用 claim 工具的时候；也允许 `slot` 存在）。否则为 `busy`，原因 `no_idle_resident_instance`（参数 `{"groups": [...]}`）。
- **claimable 的 `max_concurrent` 组**：`max_concurrent: null` 或非 closed 实例数小于 `max_concurrent` 时可用；容量满时为 `busy`，原因 `no_claim_capacity`（参数 `{"groups": [...]}`）；`max_concurrent: 0` 不可用。
- **混合 `count` 与 `max_concurrent`**：两组都忙碌时两条原因都会出现，`count` 组原因在前。
- **没有合格组**：状态为 `none`。
- 资格汇总与资格预览的 `requirements` 都包含 `max_claims`（`null` 或非负整数）。`max_claims: 0` 本身不改变资格状态（可能仍为 `available`），但会把 `dispatch.claim_state` 置为 `unavailable`。
- 资格计数统计的是实例组数量，不是席位数；实际同时认领数由开放席位与 `max_claims` 限制。

### 派发模式

- `active_trigger`：默认模式。可由 Coordinator/操作员通过 `dispatch_task` 主动提交任务，也可由现有触发规则在容量可用时自动承接。组的 `claimable` 设置不影响 `active_trigger`。
- `passive_claim`：池化申领模式。任务记录和触发发生项保持开放，运行器不自动创建绑定任务/触发规则的候选执行；符合条件且有效 `claimable` 的实例组认领席位：
  - `claimable` 的常驻 `count` 组由未绑定常驻实例调用 `task.available` / `task.claim` 主动认领；
  - `max_concurrent` 组只有在显式 `claimable: true` 且两个 claim 工具都显式启用时，才可由 `Runtime.reconcile()` 按需创建未绑定认领工作实例（`claim_candidate: true`），首轮调用 claim 工具，认领成功后下一轮执行；
  - 任务级 `max_claims` 限制该任务跨全部事件、角色和席位同时有效的认领总数。

### 被动申领（passive_claim）

#### 席位、上限与可认领组

- **席位来源**：`triggers.<rule>.roles: {role: N}` 中的 `N` 是一次发生项该角色的名额，按 `role:index` 形成 `N` 个席位。每个席位同时最多有一个 live claim；同一任务可匹配多条触发规则、多个角色或多个审核轮次。开放席位总数是并发认领的可能上限。
- **任务上限**：`domain.max_claims` 是任务级“同时有效认领数”上限，跨全部匹配触发事件、角色和席位统计。有效并发认领上限 = min(开放席位数, `max_claims`)；省略 `max_claims` 时仅受开放席位数限制。`0` 表示该任务不可被动认领；非法值 fail closed。
- **可认领组 `claimable`**（`deployment.instance_groups.<group_id>.claimable`，可选布尔值）：
  - 缺省：`count` 常驻组为 `true`；`max_concurrent` 组为 `false`。
  - 显式 `claimable: true`：允许该组被动认领，包括 `max_concurrent` 组按需生成未绑定认领工作实例。
  - 显式 `claimable: false`：即使是 `count` 常驻组也不允许被动认领。
  - 加载器校验必须是布尔值；不写时不会把默认值写回源配置。
  - 工作台「运行设置 → 模型与实例」的实例组编辑表单提供「被动认领 / Passive claiming」下拉：默认（按实例组类型）/ 允许 / 不允许。
- **工具显式启用**：`task.available` / `task.claim` 不会被 `tools: all` 自动启用；必须至少一个显式 `tools` 列表包含它们，且所有显式层（角色/实例组/步骤）交集都保留；项目需有 `triggers`；组必须有效 `claimable`。可认领的 `max_concurrent` 组还需要两个 claim 工具都显式启用。
- `Runtime.reconcile()` 对 `passive_claim` 任务不会自动创建绑定任务/trigger 的候选执行；`active_trigger` 路径不变。

#### 两类可认领组如何运行

- **常驻 `count` 且 claimable 的组**：仍由常驻未绑定实例主动调用 `task.available` → `task.claim`。这里的“未绑定”指 `status` 为 `idle`/`prepared`，无 `task_ref`/`trigger`/`close_mode`；允许有 `current_execution`——正在未绑定轮次中调用 claim 工具正是支持的路径。
- **可认领的 `max_concurrent` 组**（显式 `claimable: true` 且两个 claim 工具显式启用）：
  - `Runtime.reconcile()` 在有适合该组且开放的 passive 席位时，按容量自动创建**未绑定**的认领工作实例：无 `trigger`/`task_key`/`task_ref`，标记 `claim_candidate: true`，不会设置 `close_mode`（以不阻塞调度器）。
  - 有限 `max_concurrent` 按容量（非 closed 实例数 < 上限）；`max_concurrent: null` 按组内未绑定数量与开放席位数限制，不会在重复 reconcile 中无限增发。
  - 认领工作实例第一轮调用 `task.available` / `task.claim`；认领成功后绑定本机实例、清除 `claim_candidate`，本轮结束，下一轮绑定执行任务。
  - 任务完成/终止后按现有逻辑关闭并释放 claim；若第一轮没有认领到任务（例如席位已被其他实例抢走），本轮结束后自动关闭（`close_reason: no_bound_task`），不无限循环。
  - 桌面/主机调度候选查询（`store.host_dispatch_candidates` 与 `desktop_plugin._candidates`）也会识别 `claim_candidate` 未绑定实例，确保它们能被实际调度。
- 调用 claim 工具还要求当前 execution grant 有效、实例尚未绑定任务，且席位开放（未 `closed`、未写入 `results`、事件无 `resolution`）、任务未终局、实例有来源记录读取权限，并满足角色、能力、模型和执行端资格。
- **每实例仍是单活跃任务**：一个实例同一时间只能绑定/执行一个任务（执行模型结构约束，不是可配置策略）；需要更多并发时，配置更多常驻 `count` 实例、可认领的 `max_concurrent` 组容量或更多实例组。

#### 示例配置

```yaml
# characters/pool_worker.yaml
name: 池化研究者
capabilities: [literature_review]
tools:
  - state.get
  - state.query
  - state.append
  - state.set_status
  - task.reply
  - task.available
  - task.claim

# agents.yaml
triggers:
  literature_tasks:
    material: tasks
    where: {status: pending}
    roles: {pool_worker: 1}   # 每次发生项 1 个席位；可调大以提供更多并发席位

deployment:
  instance_groups:
    resident_workers:
      character: pool_worker
      count: 2
      claimable: true          # count 常驻组缺省即为 true；也可显式写 false 禁止被动认领
      model: YOUR_MODEL_ID
      capabilities: [literature_review]
    burst_workers:
      character: pool_worker
      max_concurrent: 2
      claimable: true          # 显式允许触发并发组按需创建未绑定认领工作实例
      model: YOUR_MODEL_ID
      capabilities: [literature_review]

# states/tasks.yaml
kind: list
initial_status: pending
status_values: [pending, done, cancelled]
domain_fields:
  title: {type: string, required: true, description: 任务标题}
  goal: {type: string, description: 任务目标与验收标准}
  required_capabilities:
    type: array
    items: string
    description: 承接实例必须全部具备的能力标签
  allowed_roles: {type: array, items: string, description: 允许承接的角色}
  allowed_models: {type: array, items: string, description: 允许使用的模型}
  allowed_executors: {type: array, items: string, description: 允许的执行端}
  dispatch_mode: {type: string, enum: [active_trigger, passive_claim], description: 派发模式}
  max_claims:
    type: integer
    minimum: 0
    description: 同一任务同时有效认领上限
```

```yaml
# task.delegate 的 fields 或 Coordinator dispatch 的 fields 示例
title: 核对三条引文
dispatch_mode: passive_claim
max_claims: 2
```

角色 `tools` 按实际需要省略或添加；要启用被动申领，必须显式包含 `task.available` 和 `task.claim`。建议同时给经常需要读写材料或提交结论的角色保留所需的 `state.*` 与 `task.reply` 等工具。工作台「运行设置 → 模型与实例」的实例组编辑表单提供「被动认领 / Passive claiming」下拉：默认（按实例组类型）/ 允许 / 不允许；保持默认不会把 `claimable` 写回源配置。

#### 工具与工作流

- `task.available`：只读工具。仅允许已注册实例在当前活跃 execution grant 下、尚未绑定任务且所属组有效 `claimable` 时调用（项目需有 `triggers`）。输入只接受可选的 `limit`（1–50，默认 20）。返回当前实例符合资格、席位开放且可读的 `passive_claim` 任务列表，字段包括 `task_id`、`material`、`record_id`、`title`、`rule_id`、`event_id`、`role_id`、`index`、`requirements`（含 `dispatch_mode`、四类资格限制和 `max_claims`）和 `created_at`；不返回提示词、凭证或执行配置。无可用任务时返回 `{"items": [], "reason": ...}`，原因包括 `instance_closed`、`task_already_bound`、`no_triggers`、`claim_not_enabled` 或 `no_claimable_tasks`（达到 `max_claims` 上限的任务不会出现在列表中，通常归为 `no_claimable_tasks`）。非实例或未注册实例调用会报 `claim_requires_resident_instance`，execution grant 无效会报 `execution_not_active`。
- `task.claim`：输入仅 `task_id`（来自 `task.available`）。仅允许所属组有效 `claimable`、尚未绑定任务且持有当前 execution grant 的已注册实例调用。会校验任务仍为 `passive_claim`、角色/能力/模型/执行端资格、席位开放且未认领、有来源读取权限，并先在本地写入实例绑定，再提交共享控制命令 `kind="claim_task"`。共享状态事务原子校验执行 grant、身份、未绑定执行、slot、event/source 状态、`dispatch_mode`、`allowed_roles`、`max_claims`、单实例单 claim 和项目状态，在既有 `control["claims"][task_key]` 中写入 claim（`mode: "passive_claim"`，含 `claimed_at`、`claim_id`、`task_ref`、`trigger` 等字段）；不占预算、不占 `slots`、不创建 execution。**当前执行仍保持未绑定，本轮不会立即开始研究**；本轮结束后，下一轮该实例才收到绑定任务输入并开始执行。成功回执标记 `next_round: true`。典型错误码包括 `task_claimed`、`instance_already_claimed`、`task_already_bound`、`execution_already_bound`、`task_not_claimable`、`eligibility_denied`、`trigger_source_unreadable`、`claim_not_enabled`、`claim_limit_reached`（共享控制层 details 含 `{"max_claims": N}`）、`trigger_completed`、`project_stopped`、`execution_not_active`、`execution_finished`、`invalid_task_requirements`、`invalid_task_id` 和 `invalid_arguments`。`claim_requires_resident_instance` 仅保留用于调用方不是已注册实例执行（以及实例已关闭或正在停止）的场景，不再表示“只有常驻组可以认领”。畸形资格字段 fail closed：工具层可能返回 `task_not_claimable`（`reasons` 含 `invalid_requirements`），共享控制层返回 `invalid_task_requirements`。
- **工具门控**：`task.available` 与 `task.claim` 不会被 `tools: all` 自动启用；角色、实例组或步骤的至少一个显式 `tools` 列表必须包含它们，且所有显式层（角色/实例组/步骤）的交集都须保留，项目必须存在 `triggers`，且实例组必须有效 `claimable`。可认领的 `max_concurrent` 组还必须把两个工具都显式启用，才能按需创建认领工作实例并运行未绑定认领轮次。工作台配置库的角色工具选择器为这两个工具提供了显式勾选项，默认不勾选；勾选后写入显式 `tools` 列表。
- **建议提示词**：角色提示词应指示未绑定实例：本轮尚未绑定任务时，先调用 `task.available` 查看可申领任务，再调用 `task.claim` 领取一个；领取提交后结束本轮，不要在当前轮开始研究。下一轮将收到绑定任务输入。

#### 认领互斥、释放与租约

- 共享认领仍保存在既有 `control["claims"][task_key]` 中，不新建表或队列。
- **原子校验与互斥**：`claim_task` 在共享状态事务中校验执行 grant、身份、未绑定执行、slot、event/source 状态、`dispatch_mode`、`allowed_roles`、`max_claims`、单实例单 claim 与项目状态；同一实例、同一席位的重复提交幂等并保留原 `claim_id`；其他实例争抢同一席位返回 `task_claimed`；同一实例已有另一个 claim 返回 `instance_already_claimed`；达到任务上限返回 `claim_limit_reached`（控制层 details `{"max_claims": N}`）；`admit` 新建 passive claim 时同样执行 `max_claims` 校验。工具层在提交前还会核对能力、模型、执行端、角色资格与来源可读性。
- 工具层成功受理后本地实例已绑定任务，再次调用 `task.claim` 返回 `task_already_bound`；同一 `call_id` 重放返回原回执。无资格、非 `passive_claim`、执行或实例已绑定、非法 slot、席位已关闭、已有 `event.results` 或 `event.resolution` 等都会被拒绝。
- **释放回池**：任务未终局时（没有 `event.resolution`、没有该席位 `event.results`、不匹配角色 `task_completion`、源记录未作废或缺失），实例停止/关闭触发 `release` 只删除 claim，不关闭 event seat；其他合格可认领实例可以再次 `task.claim` 该回池任务。
- **终局关闭**：任务已终局时（存在 `event.resolution`、该席位已有 `event.results`、匹配角色 `task_completion`、源记录作废或缺失），沿用 `close_claim` 标记 `event.closed`，不再开放该席位。
- **网络租约**：现有 `expire_leases` 会在节点租约到期时 fence 旧执行并删除 claim/slot（不伪造退出）；任务席位保持可重新认领。没有额外的独立 claim 定时器；claim 的租约依附于现有实例/节点生命周期、真实退出确认与 `release`。
- **释放路径**：当前没有独立的 `task.release` 或 `task.renew` 工具，也没有独立 claim TTL。释放依赖实例停止/关闭触发的 `release`、真实退出确认后的释放，以及现有节点租约到期。

#### 任务中心 claim_state 与资格原因

任务视图的 `dispatch` 对象包含 `mode` 与 `claim_state` 两个字段。`claim_state` 的判定顺序为：资格字段无效 → `unknown`；非 `passive_claim` → `null`；`max_claims <= 0` → `unavailable`；存在该任务的 live claim → `claimed`；资格状态 `available` → `claimable`；资格状态 `unknown` → `unknown`；其余 → `unavailable`。此外，归一状态为 `completed`/`cancelled` 或没有开放席位时，`claimable` 降为 `unavailable`。

| `claim_state` | 含义 |
| --- | --- |
| `null` | 非 `passive_claim`（有效 `active_trigger`） |
| `claimed` | `passive_claim` 任务已有 live claim |
| `claimable` | 无 claim、资格状态为 `available`，且任务未完成/取消并存在开放席位 |
| `unavailable` | 无 claim 且当前不可申领：`max_claims <= 0`、无合格可认领组、可认领组忙碌、无开放席位或任务已终局 |
| `unknown` | 资格字段无效或资格状态为 `unknown` |

被动认领资格原因码：

| 原因码 | 场景 | 参数 |
| --- | --- | --- |
| `claim_not_enabled` | `passive_claim` 任务中未启用 `claimable` 的实例组（`matched=False`，保留能力/模型/执行端解析信息） | `{"group": group_id}` |
| `no_idle_resident_instance` | 可认领 `count` 组没有空闲且未绑定的常驻实例 | `{"groups": [...]}` |
| `no_claim_capacity` | 可认领 `max_concurrent` 组容量已满或 `max_concurrent: 0` 不可用 | `{"groups": [...]}` |
| `capacity_exhausted` | `active_trigger` 任务的合格组当前没有可用容量 | `{"groups": [...]}` |

混合 `count` 与 `max_concurrent` 可认领组同时忙碌时，两条原因都会出现，`count` 组原因在前。任务已完成、已取消或没有开放席位时不会显示 `claimable`。

工作台任务列表与详情分别显示派发模式标签（如“主动触发”“被动申领”）和独立的 `claim_state` 徽章（“可申领”“已申领”“暂不可申领”“申领状态待确认”），不把申领状态混入派发模式。任务中心详情在设置 `max_claims` 时显示「认领上限 / Claim limit」；资格汇总与资格预览的 `requirements` 都包含 `max_claims`（`null` 或非负整数）。

### 工作台任务中心

打开课题工作台的「任务中心」（`#tasks`）可查看：

- 顶部状态摘要：待处理、进行中、需关注、已完成；
- 按状态、类型、工单类型（`workflow_kind`）、角色、派发模式和可领性筛选，以及标题搜索；配置 `workflow` 时还可勾选「仅看最新一棒」（`latest_only`）；
- 任务列表行：归一状态、类型与角色、派发模式标签、`claim_state` 徽章、可领性、发生项/派工/活跃执行计数与更新时间；工单任务还显示 `workflow` 标题、工单类型与交接链步数；
- 任务详情：状态依据、任务字段、派发模式与 `claim_state`、触发事件/席位、关联执行摘要、资格候选与原因（含能力要求、允许角色/模型/执行端与认领上限）、只读动作；工单任务还显示 `workflow` 契约与交接视图（`title`、`description`、`input_schema` / `output_schema`、实际 `input` / `output`、`routes`（含 `map`）、所针对材料的钉住版本与 stale 标记、`input_pins`（`pinned_revision` / `current_revision` / `stale`））以及工单链 `workflow_chain`；
- 窄屏下列表与详情切换，支持 `#tasks/<task_id>` 深链。

页面只读，不直接创建、编辑或派发任务；所有动作是否可用由后端返回的 `actions[].decision` 决定。外部任务仍使用独立页面。

### HTTP 接口

| 方法与路径 | 权限 | 用途 |
| --- | --- | --- |
| `GET /api/workbench/tasks` | 操作员或本机只读视图 | 分页列出任务。参数：`q`、`status`、`kind`、`workflow_kind`、`latest_only`、`task_type`、`stage`、`priority`、`role`、`dispatch_mode`、`eligibility`、`cursor`、`limit`（1–100，默认 30） |
| `GET /api/workbench/tasks/{task_id}` | 操作员或本机只读视图 | 返回任务详情、席位、执行摘要、资格候选和只读动作 |
| `POST /api/workbench/tasks/eligibility-preview` | 仅操作员 | 根据给定的资格字段预览候选组与可承接性；无副作用。请求体可写为 `{"requirements": {...}}`，也可直接传资格字段对象；支持 `dispatch_mode`、四类资格限制与 `max_claims`，未知字段或非法值返回 `invalid_task_requirements`；响应的 `requirements` 回显规范化字段（含 `max_claims`） |
| `POST /api/coordinator/tasks/dispatch` | 仅操作员 | 通过现有交办规则创建正式任务；`active_trigger` 请求运行器正常承接，`passive_claim` 只进入任务池、不自动创建绑定执行；支持 `X-Operation-ID` 幂等 |

列表响应结构：

```json
{
  "items": [],
  "next_cursor": null,
  "summary": {"total": 0, "by_status": {}},
  "facets": {"kinds": [], "roles": [], "dispatch_modes": []},
  "generated_at": "2026-01-01T00:00:00+00:00"
}
```

当项目声明 `workflow` 时，列表响应顶层还包含 `workflow` 汇总（`material`、`material_label`、`tasks`、`watchers`），其中 `tasks[]` 含 `title`、`description`、`input_schema`、`output_schema`、`routes`、`on_result` 与各状态计数；列表项和详情视图都带 `workflow` 对象（字段见「Workflow 任务契约视图」：`title`、`description`、`input_schema`、`output_schema`、`input`、`output`、`routes`（含 `map`）、`input_pins`（`pinned_revision` / `current_revision` / `stale`））。详情响应另含 `workflow_chain` 工单链。

每个任务视图（列表项与详情）的 `dispatch` 字段：

```json
{"mode": "passive_claim", "claim_state": "claimable"}
```

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `dispatch.mode` | `active_trigger` / `passive_claim` / `unknown` | 源记录的派发模式；资格字段无效时为 `unknown` |
| `dispatch.claim_state` | `null` / `claimable` / `claimed` / `unavailable` / `unknown` | 如上表所述；`active_trigger` 为 `null`，资格字段无效时为 `unknown` |

### Coordinator 受控派发

操作员侧 MCP 插件提供两个工具：

- `task_center`：`action=list|get|preview`，只读查看任务中心、单任务详情或做资格预览；不写状态、不启动执行。
- `dispatch_task`：主动触发入口。调用前必须向用户展示 `rule`、`fields`（特别是资格字段、`max_claims` 与 `dispatch_mode`）、`replace_id` 和预期影响，并等待确认。它只通过既有交办规则和 state 通道创建任务，然后请求运行器同步承接。

服务端派发约束：

- 复用 `tools/tasks.py::delegate()` 的规则校验与字段翻译，与模型调用 `task.delegate` 同一路径；
- 拒绝带 `result` 的审核规则（`review_rule_not_dispatchable`），不能代替审核或写研究结论；
- 写前先计算 `matched_group_ids`。`active_trigger` 沿用正常资格匹配；`passive_claim` 只把有效 `claimable` 的组计入 `eligible_groups`。没有任何合格组时返回 `no_eligible_instance`，不产生任务记录或触发事件；`passive_claim` 模式下 details 另带 `reason: "claim_not_enabled"`。若只有未启用 `claimable` 的 `max_concurrent` 组匹配，会被拒绝；显式 `claimable: true` 的 `max_concurrent` 组则可作为合格组。`active_trigger` 仍正常承接；
- `fields.max_claims` 会随任务写入并回显在回执的 `requirements` 中；回执还返回 `eligible_groups`、`dispatch`、`reconcile_requested` 与可能的 `reconcile_error`；
- 同一 `X-Operation-ID` 与相同请求返回同一回执；相同 ID 不同正文报冲突；
- 提交成功后尝试唤醒运行器同步；`active_trigger` 由运行器正常承接，`fields.dispatch_mode: "passive_claim"` 只创建任务记录并进入任务池，不自动创建绑定执行。`dispatch.note` 说明任务以 `passive_claim` 方式进入任务池、本次派发不自动创建执行；
- 若唤醒/协调失败不回滚已提交任务，并在结果中报告 `reconcile_error`；
- 不返回提示词、字段正文之外的执行配置或任何凭证。

### 边界与已知限制

- 任务中心是只读投影，不是第二套任务引擎，也不保存独立的任务状态；任务材料、触发与执行回执仍是权威事实。
- 当前列表会读取本节点可见的共享控制记录；尚未增加独立的全文检索或跨节点聚合索引。
- 列表页为避免读取大量本机历史执行，仅在详情中补充本机 `unknown` 等精细执行状态；共享执行授权与认领仍用于列表状态。
- `claimable` 缺省为 `count` 常驻组允许、`max_concurrent` 组不允许；让 `max_concurrent` 组参与被动认领需要显式 `claimable: true`，并在角色/实例组/步骤的显式 `tools` 中保留两个 claim 工具；`claimable: false` 的组不会暴露 claim 工具。
- `task.available` / `task.claim` 需要显式 `tools` 选择，`tools: all` 不会自动开启，避免给全部旧角色自动增加工具。
- 本轮 `task.claim` 成功后不会在当前轮立即开始研究：当前执行仍保持未绑定，若本轮继续调用 `state.*` 工具仍按旧未绑定权限处理；下一轮才绑定任务输入并开始执行。
- 每实例同一时间只能绑定/执行一个任务（执行模型结构约束，不是可配置策略）；需要更多并发时，配置更多常驻 `count` 实例、可认领的 `max_concurrent` 组容量或更多实例组。
- 没有独立 `task.release` / `task.renew` 工具或 claim 独立 TTL；释放依赖实例停止/关闭的 `release`、真实退出确认与现有节点租约。
- 若 claim 前后进程崩溃：工具先写本地实例绑定再提交共享 claim，共享提交被拒会回滚本地绑定；claim 的权威记录始终在共享 `control/claims` 中。未在首轮认领到任务的 `claim_candidate` 工作实例会以 `no_bound_task` 关闭；未确认执行的恢复仍遵循既有 `unknown` 规则。
- 任务中心不取代审核权限：验收结论仍由配置的角色与状态转换决定。

## English

The Task Center is a **read-only unified projection** over existing research state. For migrated templates, shared `tasks` records compiled from top-level `tasks:` are projected directly as flat tasks without requiring trigger events. For non-migrated templates and legacy `workflow`, task-material records, trigger occurrences, slots, claims, execution receipts, and review outcomes are combined into user-facing task views. It adds no second task table, queue, or scheduler.

### What appears in the Task Center

One shared material record maps to one top-level task. For task materials that use triggers or legacy `workflow`, multiple trigger rules, role slots, or review rounds for the same record are grouped under that task:

- trigger events come from `control/trigger_events/*`, with `source` pointing at the task-material record;
- `roles` under each event are network-wide slots, expanded into `role:index` seats;
- seats join read-only summaries of `control/claims/*`, `control/executions/*`, and local `instances`/`executions`;
- review outcomes come from `event.resolution`, `event.results`, and the source record's status/status note;
- only shared records and fields readable by the caller are projected; prompts, execution specs, tool bindings, session IDs, host credentials, and execution tokens are never returned.

The separate external task desk (`/external/tasks/`, `/api/external/v1`) is not mixed into this list.

### Normalized states

Template-specific raw states are normalized as follows. An ordinary `done` is not guessed to be "accepted" without a configured outcome mapping:

| Code | Label | Meaning |
| --- | --- | --- |
| `pending` | To do | Task exists but has no confirmed claim or execution yet |
| `active` | In progress | A live claim, execution grant, or running instance exists |
| `waiting` | Waiting | Waiting for feedback, discussion replies, or another runtime condition; no model is currently executing |
| `needs_attention` | Needs attention | Blocked start, `unknown` execution, returned revision, or failure |
| `completed` | Completed | Material state or review outcome is explicitly terminal; `outcome` distinguishes `accepted`/`done` and similar |
| `cancelled` | Cancelled | Record was invalidated, trigger superseded, or task formally withdrawn |
| `unknown` | Status pending confirmation | Evidence is insufficient or the result is not mapped; never guessed |

`event.closed` only means a seat finished and was released; it is not success. Independent seat results live in `event.results` without automatically changing the source record, so the view checks both.

### Task fields: eligibility and dispatch mode

Task materials that use triggers or legacy `workflow` may declare these optional `domain_fields`; omitting them keeps unrestricted eligibility, active triggering, and no extra claim cap. Flat tasks from top-level `tasks:` use their own `dispatch`/`assignee`/`priority` contract described under "Task-contract view (`tasks`)":

| Field | Type | Meaning |
| --- | --- | --- |
| `required_capabilities` | string array | Candidate groups must have **all** of these operator-declared capability labels |
| `allowed_roles` | string array | Candidate roles must be listed here; intersected with trigger-rule role slots |
| `allowed_models` | string array | The resolved concrete model must exactly match one entry |
| `allowed_executors` | string array | Executor ID or kind must match one entry (for example `pi`, `codex`, `host`) |
| `dispatch_mode` | `active_trigger` / `passive_claim` | Dispatch mode; defaults to `active_trigger` |
| `max_claims` | nonnegative integer | Simultaneously **live** claim limit for the task, counted across all matching trigger events, roles, and seats; omitted means no extra cap beyond open seats; `0` means the task cannot be passively claimed |

Additional `max_claims` rules:

- It caps simultaneously live claims, not lifetime claims. Releasing a claim on a non-terminal task returns capacity to the pool so another claim can be made.
- Integer state fields do not accept `null`. Omit the field to mean no extra cap; eligibility preview and requirements parsing also treat `None` as no extra cap.
- Negative numbers, booleans, and non-integers fail closed as `invalid_task_requirements`.
- `triggers.<rule>.roles: {role: N}` declares `N` seats for that role in one occurrence. Each seat holds at most one live claim at a time. A task may match multiple trigger rules and roles, and the total open seat count bounds possible concurrent claims. Effective concurrent claims = min(open seats, `max_claims`); when `max_claims` is omitted only open seats bound claims.

Example task material:

```yaml
kind: list
initial_status: pending
status_values: [pending, done, cancelled]
domain_fields:
  title: {type: string, required: true, description: Task title}
  goal: {type: string, description: Objective and acceptance criteria}
  required_capabilities:
    type: array
    items: string
    description: Capability labels all candidate groups must provide
  allowed_roles: {type: array, items: string, description: Allowed roles}
  allowed_models: {type: array, items: string, description: Allowed models}
  allowed_executors: {type: array, items: string, description: Allowed executors}
  dispatch_mode: {type: string, enum: [active_trigger, passive_claim], description: Dispatch mode}
  max_claims:
    type: integer
    minimum: 0
    description: Maximum simultaneously live claims for one task
```

Example task domain values (`task.delegate` `fields` or Coordinator `dispatch_task` `fields`):

```yaml
title: Verify three citations
dispatch_mode: passive_claim
max_claims: 2
```

### Workflow task-contract view

When a project configures `workflow` in `agents.yaml`, each work-item record is still projected as one task (`kind` is `task`, or `review` when determined by the work-item type); task list items and details carry a `workflow` object in addition to the existing fields (omitted when `workflow` is not configured). The list response also carries a top-level `workflow` summary with `material`, `material_label`, `tasks` (contract metadata and counts per work-item type), and `watchers`.

Each task view's `workflow` contains:

| Field | Shape | Meaning |
| --- | --- | --- |
| `title` | string | Custom title of the work-item type; falls back to the type ID when omitted |
| `description` | string or `null` | Work-item type description; `null` when omitted |
| `guide` | string or `null` | Operator-authored user guide; `null` when omitted. Display only; it does not affect dispatch. |
| `input_schema` | array | Input field contract, each item `{name, type, required, description, enum, pin}`; `[]` when undeclared |
| `output_schema` | array | Output field contract with the same item shape; `[]` when undeclared |
| `input` | object | Actual `domain.input` of this work item, projected through the caller's readable fields; `{}` when not written |
| `output` | object | Actual `domain.output` of this work item, present only after the bound execution submits a result through `task.reply`; `{}` when not written |
| `routes` | array | Ordered route list, each item `{outcome, target, map}`. `target` is the next work-item type, `finish`, or `wait`; `map` maps each target input field to a source path, such as `{"editor_note": "output.completion_note"}` |
| `input_pins` | array | Projection of `domain.pins`, each item `{field, material, record_id, pinned_revision, current_revision, record_state, stale, readable}` |

Additional conventions:

- `routes` preserves the declaration order of `on_result`; the flat `on_result` field remains available as `{outcome: target}` (taking `task` from object routes). `workflow` also keeps `ticket_kind`, `outcomes`, `assignee`, `claim`, `subject` (with `pinned_revision` / `current_revision` / `stale`), `parent`, `outcome_route`, `next_kind`, and chain position fields `chain_step` and `is_latest_in_chain`.
- `input_pins[].pinned_revision` is the version pinned when the work item was created, and `current_revision` is the pinned record's current version. While the work item is open, `stale` is `true` when the record version has changed or the record was invalidated; pins on terminal work items are not marked stale. When the caller cannot read the pinned record, `readable` is `false`, no title or content is leaked, `current_revision` and `record_state` are `null`, and `stale` is not inferred.
- The list response's top-level `workflow.tasks[]` also includes `title`, `description`, `guide`, `input_schema`, `output_schema`, `routes`, plus `outcomes`, `on_result`, `assignee`, `subject`, `claim`, `max_claims`, and per-status counts; `watchers[]` lists watch rules.

### Task-contract view (`tasks`)

When a project configures the top-level `tasks` block in `agents.yaml`, shared records in its material (default `tasks`) are projected **directly as top-level tasks without requiring `trigger_events`**. One record is one flat task: records are never grouped by `parent` / `children`, and `workflow` / `workflow_chain` are not returned. The existing `workflow` and native-trigger projections remain unchanged.

Danus, Pharos, `pharos-simple`, Xean, Virtual Lab, STORM, SciAgents, Aletheia, the three team templates, and both paper templates use this view; their task types, stages, `stage_results`, `priority_history`, and `task_type` metadata come from each template's top-level `tasks:` block.

List items and details retain common fields and add `projection: "task_contract"` plus:

| Field | Meaning |
| --- | --- |
| `type_id` / `type_title` / `type_description` | Task type and display metadata; `kind` keeps the coarse `task` / `review` compatibility value |
| `lifecycle_status` / `lifecycle_status_raw` / `normalized_status` | Projected system lifecycle. Records store `pending / waiting / suspended / completed / failed / cancelled`; a live claim or execution projects as `active` (an idle claim may show `pending` / `active`). `normalized_status` remains available for legacy summaries and filters |
| `stage` | Current business stage: `id`, `title`, `index`, `total`, `known`; details also include the stage `result_schema`, `routes`, `assignee`, `dispatch`, and `attempt` |
| `priority` / `priority_label` / `priority_rank` | Current priority `P0`–`P3` (P0 highest) |
| `outcome` / `outcome_label` | Final business conclusion once completed; empty while open |
| `dispatch`, `assignee`, `roles` | Current dispatch mode (`dedicated` / `assigned` / `claimed`), responsible role, and related roles |
| `stage_results` | Details only: append-only stage-result history with stage, attempt, outcome, result, reason, evidence_refs, actor, and actual `transition` |
| `priority_history` | Details only: priority changes `{from, to, reason, at}` |
| `task_type` | Details only: task type, ordered stages, per-stage result contracts and routes, and final outcomes |
| `evidence_refs`, `waiting_reason`, `input`, `claim`, `transfer` | Details only: ACL-projected evidence refs (unreadable targets reveal no title/revision/stale), wait reason, input projection, current claim summary, and latest transfer info |

The list response also carries a top-level `task_contract` summary (material, task types, stages, priorities, and counts) without overwriting the legacy `workflow` summary. Filters and facets add `task_type`, `stage`, and `priority`; `status` continues to filter by `normalized_status`.

The Task Center remains a read-only projection: configured `routes` describe business destinations and are never projected as executable write actions.

### Capability labels (operator-declared)

Capability labels are declared only by operators or shared-configuration publishers; model output, task records, and model self-reports are never evidence of capability. A role provides defaults/upper bounds, and a local instance group may narrow them:

```yaml
# characters/designer.yaml
name: UI Designer
capabilities: [ui_design, frontend]

# agents.yaml
deployment:
  instance_groups:
    ui_workers:
      character: designer
      count: 2
      model: YOUR_UI_MODEL
      capabilities: [ui_design]
```

- Role `capabilities` are shared configuration; group `capabilities` are local deployment settings.
- A group inherits the role's labels when omitted; an explicit `[]` means no labels.
- When the role declares `capabilities`, a group must be a subset and cannot add labels the role lacks.
- Labels are non-empty printable strings of at most 64 characters, without duplicates.

### How eligibility is enforced

1. **Task Center and eligibility preview** evaluate current configuration, effective group capabilities, and local active instances into `available`, `busy`, `none`, or `unknown`. `unknown` is never shown as zero candidates.
2. **Runtime admission**: for `active_trigger` tasks, before `Runtime.reconcile()` creates bound candidate instances for a pending trigger event, it reads the source record's requirements and only creates candidates for eligible groups. Legacy tasks without requirements keep their original behavior. Tasks with `dispatch_mode: passive_claim` are not on that automatic bound path: claimable `count` groups are claimed by unbound resident instances, while claimable `max_concurrent` groups get **unbound** claim work instances created by the runtime according to capacity; those workers then call the claim tools, as described below.
3. **Pre-execution recheck**: before reserving budget, slots, or shared admission, `Runtime.prepare_execution()` checks eligibility again against the current configuration and step-resolved settings; mismatch returns `eligibility_denied` without leaving a grant. For an unbound round in a `max_concurrent` group, the round is allowed only when the group is effectively `claimable` and both claim tools are explicitly enabled; otherwise it returns `trigger_required`.
4. **No privilege expansion**: `allowed_models` cannot bypass role `model_policy`; `allowed_roles` cannot bypass trigger slots, placement, or read permissions; capability labels grant no material, tool, or model permissions.

For `passive_claim` tasks, the Task Center and eligibility preview evaluate each configured group as follows:

- **Non-claimable groups** are always `matched=False` with reason `claim_not_enabled` (params `{"group": group_id}`); capability, model, and executor resolution details are still retained in the candidate.
- **Claimable `count` resident groups** need at least one available unbound resident instance (`status` is `idle` or `prepared`, with no `task_ref`/`trigger`/`close_mode`; `current_execution` is allowed because an unbound in-progress round is exactly when the claim tools are called, and `slot` may be present). Otherwise the status is `busy` with reason `no_idle_resident_instance` (params `{"groups": [...]}`).
- **Claimable `max_concurrent` groups** are available when `max_concurrent: null` or the number of non-closed instances is below the limit; when full they are `busy` with reason `no_claim_capacity` (params `{"groups": [...]}`); `max_concurrent: 0` is unavailable.
- **Mixed `count` and `max_concurrent` groups**: both reasons can appear when both are busy, with the `count` reason first.
- **No eligible group**: status is `none`.
- The eligibility summary and eligibility-preview `requirements` both include `max_claims` (`null` or a nonnegative integer). `max_claims: 0` does not by itself change the eligibility status (it may remain `available`), but it forces `dispatch.claim_state` to `unavailable`.
- Eligibility counts count instance groups, not seats; actual concurrent claims are bounded by open seats and `max_claims`.

### Dispatch modes

- `active_trigger` (default): a Coordinator/operator may actively submit a task through `dispatch_task`, and existing trigger rules may also pick it up automatically when capacity is available. A group's `claimable` setting does not affect `active_trigger`.
- `passive_claim`: pooled claiming. The task record and trigger occurrences stay open and the runtime does not automatically create task/trigger-bound candidate executions; eligible groups whose effective `claimable` is true claim seats:
  - claimable resident `count` groups claim through `task.available` / `task.claim` from unbound resident instances;
  - `max_concurrent` groups participate only with explicit `claimable: true` and both claim tools explicitly enabled; `Runtime.reconcile()` creates unbound claim work instances (`claim_candidate: true`) on demand, which claim in their first round and execute the bound task in the next round;
  - the task-level `max_claims` caps total simultaneously live claims across all events, roles, and seats.

### Passive claim (`passive_claim`)

#### Seats, limits, and claimable groups

- **Seat source**: `N` in `triggers.<rule>.roles: {role: N}` is the number of seats for that role in one occurrence, expanded as `role:index`. Each seat holds at most one live claim at a time; a task may match multiple trigger rules, roles, or review rounds. The total open seat count is the upper bound on concurrent claims.
- **Task limit**: `domain.max_claims` caps simultaneously live claims for the task across all matching trigger events, roles, and seats. Effective concurrent claims = min(open seats, `max_claims`); when `max_claims` is omitted only open seats bound claims. `0` means the task cannot be passively claimed; invalid values fail closed.
- **Group claimability `claimable`** (`deployment.instance_groups.<group_id>.claimable`, optional boolean):
  - Omitted: `count` resident groups are `true`; `max_concurrent` groups are `false`.
  - Explicit `claimable: true`: the group may claim passively, including a `max_concurrent` group spawning unbound claim work instances on demand.
  - Explicit `claimable: false`: even a `count` resident group may not claim passively.
  - The loader requires a boolean; an omitted value is never written back into the source configuration.
  - The instance-group edit form under **Runtime settings → Models & instances** provides a **Passive claiming** selector: Default (by instance group type) / Allowed / Not allowed.
- **Explicit tool enablement**: `task.available` / `task.claim` are never auto-enabled by `tools: all`; at least one explicit `tools` list must include them and every explicit layer (role, instance group, step) must retain them; the project must have `triggers`; the group must be effectively `claimable`. A claimable `max_concurrent` group additionally needs both claim tools explicitly enabled.
- For `passive_claim` tasks, `Runtime.reconcile()` never creates task/trigger-bound candidate executions; the `active_trigger` path is unchanged.

#### How the two kinds of claimable groups run

- **Resident `count` groups with `claimable`**: unbound resident instances call `task.available` → `task.claim` actively. "Unbound" means `status` is `idle` or `prepared`, with no `task_ref`/`trigger`/`close_mode`; `current_execution` is allowed because calling the claim tools during an unbound round is exactly the supported path.
- **Claimable `max_concurrent` groups** (explicit `claimable: true` and both claim tools explicitly enabled):
  - When suitable open passive seats exist for the group, `Runtime.reconcile()` creates **unbound** claim work instances according to capacity: no `trigger`/`task_key`/`task_ref`, marked `claim_candidate: true`, and no `close_mode` (so the scheduler is not blocked).
  - Finite `max_concurrent` uses capacity (non-closed instances < limit); `max_concurrent: null` is bounded by the group's unbound instance count and open seats, so repeated reconciles do not spawn unboundedly.
  - A claim work instance calls `task.available` / `task.claim` in its first round; on success it binds the local instance, clears `claim_candidate`, ends the round, and receives the bound task input in the next round.
  - After the task completes or terminates, the existing logic closes the instance and releases the claim; if the first round does not claim a task (for example another instance took the seat), the round ends and the instance closes automatically (`close_reason: no_bound_task`) instead of looping.
  - Desktop/host dispatch candidate queries (`store.host_dispatch_candidates` and `desktop_plugin._candidates`) also recognize unbound `claim_candidate` instances so they are actually scheduled.
- Calling the claim tools additionally requires a current active execution grant, an unbound instance, an open seat (not `closed`, no `results`, no event `resolution`), a non-terminal task, read access to the source record, and matching role, capability, model, and executor eligibility.
- **One active task per instance still holds**: an instance binds and executes at most one task at a time (a structural constraint of the execution model, not a configurable policy). For more concurrency, add resident `count` instances, claimable `max_concurrent` capacity, or more instance groups.

#### Example configuration

```yaml
# characters/pool_worker.yaml
name: Pool Researcher
capabilities: [literature_review]
tools:
  - state.get
  - state.query
  - state.append
  - state.set_status
  - task.reply
  - task.available
  - task.claim

# agents.yaml
triggers:
  literature_tasks:
    material: tasks
    where: {status: pending}
    roles: {pool_worker: 1}   # one seat per occurrence; raise it for more concurrent seats

deployment:
  instance_groups:
    resident_workers:
      character: pool_worker
      count: 2
      claimable: true          # count resident groups default to true; set false to opt out
      model: YOUR_MODEL_ID
      capabilities: [literature_review]
    burst_workers:
      character: pool_worker
      max_concurrent: 2
      claimable: true          # explicitly allow the trigger-concurrency group to spawn unbound claim workers
      model: YOUR_MODEL_ID
      capabilities: [literature_review]

# states/tasks.yaml
kind: list
initial_status: pending
status_values: [pending, done, cancelled]
domain_fields:
  title: {type: string, required: true, description: Task title}
  goal: {type: string, description: Objective and acceptance criteria}
  required_capabilities:
    type: array
    items: string
    description: Capability labels all candidate groups must provide
  allowed_roles: {type: array, items: string, description: Allowed roles}
  allowed_models: {type: array, items: string, description: Allowed models}
  allowed_executors: {type: array, items: string, description: Allowed executors}
  dispatch_mode: {type: string, enum: [active_trigger, passive_claim], description: Dispatch mode}
  max_claims:
    type: integer
    minimum: 0
    description: Maximum simultaneously live claims for one task
```

```yaml
# Example fields for task.delegate or Coordinator dispatch
title: Verify three citations
dispatch_mode: passive_claim
max_claims: 2
```

Omit or add entries to the role `tools` list as needed; passive claiming requires `task.available` and `task.claim` explicitly. Keep any `state.*` and `task.reply` tools the role needs to read materials or submit conclusions. The instance-group edit form under **Runtime settings → Models & instances** provides the **Passive claiming** selector (Default (by instance group type) / Allowed / Not allowed); leaving it at Default does not write `claimable` back into the source configuration.

#### Tools and workflow

- `task.available`: read-only. Callable only by a registered instance with a current active execution grant that is not bound to a task and whose group is effectively `claimable` (the project must have `triggers`). Its only input is optional `limit` (1–50, default 20). It returns `passive_claim` tasks that match this instance, have an open seat, and are readable, with fields `task_id`, `material`, `record_id`, `title`, `rule_id`, `event_id`, `role_id`, `index`, `requirements` (including `dispatch_mode`, the four restriction fields, and `max_claims`), and `created_at`; it never returns prompts, credentials, or execution specs. When nothing is available it returns `{"items": [], "reason": ...}` with reasons `instance_closed`, `task_already_bound`, `no_triggers`, `claim_not_enabled`, or `no_claimable_tasks` (tasks excluded by `max_claims` are not listed and normally fall under `no_claimable_tasks`). Non-instance or unregistered callers raise `claim_requires_resident_instance`; a missing or inactive grant raises `execution_not_active`.
- `task.claim`: accepts only `task_id` (from `task.available`). Callable only by an unbound registered instance with a current execution grant in an effectively `claimable` group. It validates that the task is still `passive_claim`, that role/capability/model/executor eligibility passes, that the seat is open and unclaimed, and that the instance can read the source; it writes the local instance binding before submitting the shared control command `kind="claim_task"`. The shared state transaction atomically checks execution grant, identity, unbound execution, slot, event/source state, `dispatch_mode`, `allowed_roles`, `max_claims`, one claim per instance, and project status, then writes the claim under the existing `control["claims"][task_key]` (`mode: "passive_claim"`, with `claimed_at`, `claim_id`, `task_ref`, `trigger`, and related fields); it reserves no budget, occupies no `slots`, and creates no execution. **The current execution remains unbound and does not start research in this round**; after this round ends, the next round receives the bound task input and starts execution. A successful receipt sets `next_round: true`. Typical error codes include `task_claimed`, `instance_already_claimed`, `task_already_bound`, `execution_already_bound`, `task_not_claimable`, `eligibility_denied`, `trigger_source_unreadable`, `claim_not_enabled`, `claim_limit_reached` (the shared control layer includes `{"max_claims": N}` in details), `trigger_completed`, `project_stopped`, `execution_not_active`, `execution_finished`, `invalid_task_requirements`, `invalid_task_id`, and `invalid_arguments`. `claim_requires_resident_instance` is retained only for callers that are not a registered instance execution (and for closed or stopping instances); it no longer means "only resident groups may claim". Malformed requirements fail closed: the tool layer may return `task_not_claimable` (with `invalid_requirements` in `reasons`), while the shared control layer returns `invalid_task_requirements`.
- **Tool gating**: `task.available` and `task.claim` are not enabled by `tools: all`; at least one explicit `tools` list at the role, instance group, or step level must include them, and every explicit layer must retain them; the project must have `triggers`, and the instance group must be effectively `claimable`. A claimable `max_concurrent` group must also explicitly enable both tools so it can spawn claim work instances and run unbound claim rounds. The workbench configuration library's role tool selector provides explicit checkboxes for both tools, unchecked by default; checking them writes an explicit `tools` list.
- **Prompt guidance**: role prompts should tell an unbound instance that, when the current round has no bound task, it should call `task.available` to inspect claimable tasks and then `task.claim` to claim one; after claiming, end the round instead of starting research in the same round. The bound task input arrives in the next round.

#### Claim exclusion, release, and leases

- Shared claims remain in the existing `control["claims"][task_key]`; no new table or queue is added.
- **Atomic validation and exclusion**: `claim_task` checks execution grant, identity, unbound execution, slot, event/source state, `dispatch_mode`, `allowed_roles`, `max_claims`, one claim per instance, and project status inside the shared state transaction. Repeated submissions by the same instance for the same seat are idempotent and keep the original `claim_id`; another instance contending for the same seat receives `task_claimed`; an instance that already holds another claim receives `instance_already_claimed`; reaching the task limit returns `claim_limit_reached` (control-layer details `{"max_claims": N}`). Creating a passive claim through `admit` also enforces `max_claims`. Before submitting, the tool layer checks capability, model, executor, and role eligibility plus source readability.
- After the tool succeeds, the local instance is bound to the task and a subsequent `task.claim` returns `task_already_bound`; replaying the same `call_id` returns the original receipt. Ineligible tasks, non-`passive_claim` tasks, already-bound executions or instances, invalid slots, closed seats, existing `event.results`, or an event `resolution` are rejected.
- **Release back to the pool**: while the task is not terminal (no `event.resolution`, no `event.results` for the seat, no matching role `task_completion`, and the source record is neither void nor missing), an instance stop/close triggers `release`, which only removes the claim and does not close the event seat; other eligible claimable instances can `task.claim` the returned task again.
- **Terminal close**: when the task is terminal (an `event.resolution` exists, the seat has `event.results`, role `task_completion` matches, or the source record is void or missing), the existing `close_claim` marks `event.closed` and the seat is not reopened.
- **Network lease**: the existing `expire_leases` fences old executions and removes claims/slots when a node lease expires (without faking exit); the task seat remains re-claimable. There is no extra independent claim timer; a claim's lease follows the existing instance/node lifecycle, confirmed real exit, and `release`.
- **Release paths**: there is no independent `task.release` or `task.renew` tool and no separate claim TTL. Release depends on `release` triggered by instance stop/close, release after confirmed real exit, and existing node lease expiry.

#### Claim state and eligibility reasons in the Task Center

A task view's `dispatch` object contains `mode` and `claim_state`. `claim_state` is decided in this order: invalid eligibility fields → `unknown`; not `passive_claim` → `null`; `max_claims <= 0` → `unavailable`; a live claim exists for the task → `claimed`; eligibility status `available` → `claimable`; eligibility status `unknown` → `unknown`; otherwise → `unavailable`. In addition, `claimable` is downgraded to `unavailable` when the normalized status is `completed`/`cancelled` or no open seat exists.

| `claim_state` | Meaning |
| --- | --- |
| `null` | Not `passive_claim` (a valid `active_trigger` task) |
| `claimed` | A `passive_claim` task already has a live claim |
| `claimable` | No claim, eligibility status is `available`, and the task is not completed/cancelled and has an open seat |
| `unavailable` | No claim and currently not claimable: `max_claims <= 0`, no eligible claimable group, eligible groups are busy, no open seat, or the task is terminal |
| `unknown` | Invalid eligibility fields or eligibility status `unknown` |

Passive-claim eligibility reason codes:

| Reason code | Scenario | Params |
| --- | --- | --- |
| `claim_not_enabled` | An instance group not enabled for `claimable` on a `passive_claim` task (`matched=False`; capability/model/executor resolution details are retained) | `{"group": group_id}` |
| `no_idle_resident_instance` | A claimable `count` group has no idle unbound resident instance | `{"groups": [...]}` |
| `no_claim_capacity` | A claimable `max_concurrent` group is at capacity or unavailable because `max_concurrent: 0` | `{"groups": [...]}` |
| `capacity_exhausted` | Eligible groups for an `active_trigger` task currently have no available capacity | `{"groups": [...]}` |

When both `count` and `max_concurrent` claimable groups are busy, both reasons appear with the `count` reason first. A completed or cancelled task, or one with no open seat, is never shown as `claimable`.

Workbench task rows and details show the dispatch-mode label (for example "Active trigger" / "Passive claim") and a separate `claim_state` badge ("Claimable" / "Claimed" / "Not claimable" / "Claim status pending confirmation"), keeping claim state separate from dispatch mode. Task details show **Claim limit** when `max_claims` is set; both the eligibility summary and eligibility-preview `requirements` include `max_claims` (`null` or a nonnegative integer).

### Workbench Task Center

Open **Task Center** (`#tasks`) in the project workbench to see:

- summary counts for To do, In progress, Needs attention, and Completed;
- filters for status, kind, work-item type (`workflow_kind`), role, dispatch mode, and eligibility, plus title search; when `workflow` is configured, a **Latest in chain only** option (`latest_only`) is also available;
- task rows with normalized status, kind and roles, dispatch-mode label, `claim_state` badge, availability, occurrence/assignment/active-execution counts, and update time; work-item tasks also show the `workflow` title, work-item type, and handoff-chain step;
- task details with status basis, fields, dispatch mode and `claim_state`, occurrences/seats, execution summaries, eligibility candidates and reasons (including capability requirements, allowed roles/models/executors, and the claim limit), and read-only actions; work-item tasks also show the `workflow` contract and handoff view (`title`, `description`, `input_schema` / `output_schema`, actual `input` / `output`, `routes` with `map`, the pinned version and stale flag of the subject record, and `input_pins` with `pinned_revision` / `current_revision` / `stale`) plus the `workflow_chain` work-item chain;
- single-column list/detail switching on narrow screens and `#tasks/<task_id>` deep links.

The page is read-only and never creates, edits, or dispatches tasks directly; every action is gated by backend `actions[].decision`. External tasks remain on their own page.

### HTTP API

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /api/workbench/tasks` | Operator or local read-only view | Paginated tasks. Query: `q`, `status`, `kind`, `workflow_kind`, `latest_only`, `task_type`, `stage`, `priority`, `role`, `dispatch_mode`, `eligibility`, `cursor`, `limit` (1–100, default 30) |
| `GET /api/workbench/tasks/{task_id}` | Operator or local read-only view | Task detail, seats, execution summaries, eligibility candidates, and read-only actions |
| `POST /api/workbench/tasks/eligibility-preview` | Operator only | Preview candidates and availability for supplied requirements; no side effects. The body may be `{"requirements": {...}}` or a bare requirements object; it accepts `dispatch_mode`, the four restriction fields, and `max_claims`; unknown fields or invalid values return `invalid_task_requirements`; the response `requirements` echoes normalized fields including `max_claims` |
| `POST /api/coordinator/tasks/dispatch` | Operator only | Create a formal task through an existing handoff rule; `active_trigger` asks the runtime to pick it up normally, while `passive_claim` only enters the task pool and creates no bound execution automatically; `X-Operation-ID` idempotency |

List response shape:

```json
{
  "items": [],
  "next_cursor": null,
  "summary": {"total": 0, "by_status": {}},
  "facets": {"kinds": [], "roles": [], "dispatch_modes": []},
  "generated_at": "2026-01-01T00:00:00+00:00"
}
```

When the project configures `workflow`, the list response also includes a top-level `workflow` summary (`material`, `material_label`, `tasks`, `watchers`), where `tasks[]` contains `title`, `description`, `input_schema`, `output_schema`, `routes`, `on_result`, and per-status counts; list items and detail views both carry a `workflow` object (see "Workflow task-contract view": `title`, `description`, `input_schema`, `output_schema`, `input`, `output`, `routes` with `map`, and `input_pins` with `pinned_revision` / `current_revision` / `stale`). The detail response also includes the `workflow_chain` work-item chain.

The `dispatch` field of every task view (list items and details):

```json
{"mode": "passive_claim", "claim_state": "claimable"}
```

| Field | Values | Meaning |
| --- | --- | --- |
| `dispatch.mode` | `active_trigger` / `passive_claim` / `unknown` | Dispatch mode from the source record; `unknown` when eligibility fields are invalid |
| `dispatch.claim_state` | `null` / `claimable` / `claimed` / `unavailable` / `unknown` | As described in the table above; `null` for `active_trigger` and `unknown` when eligibility fields are invalid |

### Controlled Coordinator dispatch

The operator-side MCP plugin exposes two tools:

- `task_center`: `action=list|get|preview` for read-only task views, task detail, or eligibility preview. It never writes state or starts execution.
- `dispatch_task`: active dispatch entry point. Before calling it, show the user `rule`, `fields` (especially eligibility fields, `max_claims`, and `dispatch_mode`), `replace_id`, and expected impact, then wait for confirmation. It creates a formal task only through existing handoff rules and the state channel, then asks the runtime to reconcile.

Server-side dispatch guarantees:

- reuses `tools/tasks.py::delegate()` for rule validation and field translation, the same path as model `task.delegate`;
- rejects review rules with `result` (`review_rule_not_dispatchable`); it cannot replace review or write research conclusions;
- checks `matched_group_ids` before writing. `active_trigger` uses normal eligibility matching; for `passive_claim`, only groups whose effective `claimable` is true count toward `eligible_groups`. With no eligible group it returns `no_eligible_instance` without a record or trigger event; in `passive_claim` mode details also carry `reason: "claim_not_enabled"`. A match limited to non-claimable `max_concurrent` groups is rejected, whereas a `max_concurrent` group with explicit `claimable: true` is eligible. `active_trigger` still works normally;
- `fields.max_claims` is written with the task and echoed in the receipt's `requirements`; the receipt also returns `eligible_groups`, `dispatch`, `reconcile_requested`, and possibly `reconcile_error`;
- the same `X-Operation-ID` and identical request return the original receipt; the same ID with a different body conflicts;
- after commit it asks the runtime to reconcile; `active_trigger` is picked up normally, while `fields.dispatch_mode: "passive_claim"` only creates the task record and leaves it in the pool without creating a bound execution. `dispatch.note` states that the task entered the pool as `passive_claim` and that this dispatch created no execution automatically;
- a wakeup/reconcile failure never rolls back the committed task and is reported as `reconcile_error`;
- never returns prompts, execution configuration beyond requested fields, or credentials.

### Boundaries and known limits

- The Task Center is a read-only projection, not a second task engine, and stores no separate task state; task materials, triggers, and execution receipts remain authoritative.
- The current list reads shared control records visible to this node; there is no separate full-text index or cross-node projection yet.
- To avoid loading extensive local execution history in list views, fine-grained local states such as `unknown` are added in detail views; list status still reflects shared grants and claims.
- `claimable` defaults to true for resident `count` groups and false for `max_concurrent` groups; making a `max_concurrent` group participate in passive claiming requires explicit `claimable: true` and keeping both claim tools in the explicit `tools` of every role/group/step layer; a group with `claimable: false` never exposes the claim tools.
- `task.available` / `task.claim` require explicit `tools` selection; `tools: all` does not enable them, so existing roles do not silently gain new tools.
- A successful `task.claim` does not start research in the current round: the current execution stays unbound, and any `state.*` calls later in that round retain the old unbound scope; the bound task input arrives in the next round.
- Each instance binds and executes at most one task at a time (a structural constraint of the execution model, not a configurable policy); for higher concurrency, add resident `count` instances, claimable `max_concurrent` capacity, or more instance groups.
- There is no independent `task.release` / `task.renew` tool or separate claim TTL; release relies on instance stop/close `release`, confirmed real exit, and the existing node lease.
- If the process crashes around claiming: the tool writes the local instance binding before submitting the shared claim, and a rejected submit rolls back the local binding; the authoritative claim record always lives in shared `control/claims`. A `claim_candidate` work instance that fails to claim in its first round closes with `no_bound_task`; recovery of unconfirmed executions still follows the existing `unknown` rules.
- The Task Center never replaces review permissions: acceptance still follows configured roles and transitions.
