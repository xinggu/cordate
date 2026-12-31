# 工作流：工单与交接卡

Cordate 的任务交接有两种常见写法，现在可以在同一份 `agents.yaml` 的 `workflow` 段里组合使用：

- **task-first（工单优先）**：脑子里先想到「有一件活要有人干」。每件活是一条标准工单记录：`kind`（工单类型）、`assignee`（承办角色）、`subject`（针对哪份材料）、`summary`（交接说明）、`status`（待承接或某个结论）。
- **handoff-first（交接优先）**：脑子里先想到「这份东西从谁手里交给谁」。一张交接卡就是一类工单：`assignee` 是接手方，`outcomes` 是交回什么结论，`on_result` 写每种结论之后交给哪张卡。交出方不必另写 `from`：它是上一张工单的 `assignee`，或值守规则 / 手工开单的入口。
- **watchers（值守规则）**：流程外的响应式工作。源记录确认进入条件时，自动开一张指定类型的工单。

三者共用同一层事实：**工单记录**。内核仍是现有的共享状态、角色权限、触发名额与执行准入；`workflow` 在加载时被编译成原生的材料定义、触发规则、角色授权和结项条件，作者不需要再手写这些重复部分。

## 1. 配置语法

`workflow` 是 `agents.yaml` 的可选顶层字段：

```yaml
workflow:
  material: tasks            # 可选：生成的工单材料名，默认 tasks
  tasks:
    simplify_manuscript:     # 工单类型标识，同时是派工规则名
      assignee: simplifier   # 必填：承办角色
      subject: manuscript    # 可选：工单针对的共享材料
      outcomes: [submitted]  # 可选：task.reply 可提交的结论，默认 [done]
      on_result:             # 可选：结论 → 下一张工单 / finish / wait
        submitted: review_manuscript
      claim: active          # 可选：active（默认，自动派工）或 passive（待认领池）
    review_manuscript:
      assignee: reviewer
      subject: manuscript
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise: simplify_manuscript
        author_input: wait
  watchers:                  # 可选：值守规则
    new_manuscript:
      material: manuscript
      where: {status: draft} # 可选：等值匹配，省略表示仅要求有效记录
      open: simplify_manuscript
```

### 1.1 `tasks` 字段

| 字段 | 说明 |
| --- | --- |
| `assignee` | 必填，一个已存在的角色标识。v1 每类工单一个席位。 |
| `subject` | 可选，一份共享材料。创建工单时把 `subject` 指向该材料的具体记录，并钉住其当前版本；承办角色通过 `records: subject` 的权限读取或改写它。 |
| `outcomes` | 可选，非空且不重复的字符串列表，默认 `[done]`。不能使用 `pending`、`cancelled`（工单生命周期的保留状态）。承办角色用 `task.reply` 只能提交这些结论。 |
| `on_result` | 可选，键必须是本类型的 `outcomes` 之一；值为下一张工单的类型标识、`finish`（结项）或 `wait`（等待人工处理）。未列出的结论等同 `wait`。全配置最多一个 `finish` 结论。 |
| `claim` | 可选，`active`（默认，直接派给承办角色）或 `passive`（等待有资格的实例用 `task.available` / `task.claim` 认领）。 |
| `max_claims` | 可选，非负整数，仅 `claim: passive` 时可用；同一工单同时有效的认领上限。 |

### 1.2 `watchers` 字段

| 字段 | 说明 |
| --- | --- |
| `material` | 必填，一份共享材料。 |
| `where` | 可选，记录字段的等值条件（点分路径，如 `status`、`domain.stage`）；不接受运算符对象。 |
| `open` | 必填，要开的工单类型。该类型若声明了 `subject`，必须与 `material` 相同；未声明时，值守命中的记录就是工单的 `subject`。 |

### 1.3 校验

加载配置时检查：`workflow` 只含 `material`、`tasks`、`watchers`；`tasks` 非空；类型名、角色、材料、`outcomes`、`on_result` 目标、`claim`、`max_claims` 合法；工单类型名不能与现有 `triggers` 重名；`workflow.material` 不能与已有材料文件重名；`finish` 最多一个，且不能与已有的 `project.completion` 同时出现；watcher 的 `where` 字段与 `open` 类型合法。

## 2. 编译结果

`workflow` 只存在于作者源文件。加载器在规范化视图里生成以下内容（`source_document()` 仍返回作者原文）：

1. **工单材料** `<material>`：`kind: list`、`initial_status: pending`、`status_values: [pending, cancelled, ...全部结论]`，以及固定业务字段：
   - `kind`：工单类型（必填）
   - `subject`：`record_ref`，工单针对的记录
   - `subject_revision`：`integer`，创建工单时所针对记录的版本
   - `summary`：`string`，交接说明或上一张工单的结论理由
   - `parent`：`record_ref`，产生本工单的上一张工单
   - `dispatch_mode`：`active_trigger` / `passive_claim`
   - `max_claims`：整数，可选
2. **派工触发规则**：每个工单类型生成同名规则
   ```yaml
   <task_type>:
     material: <工单材料>
     where: {domain.kind: <task_type>, status: pending}
     roles: {<assignee>: 1}
     result: [<outcomes>...]
   ```
3. **角色授权**：为每个承办角色补充工单材料的读权（`bound_record`，仅限工单字段；若该角色承担 `passive` 工单则为 `all` 以便查看可认领任务）和写权（`bound_record`，`actions: [set_status]`，`statuses` 为本角色各类工单结论的并集）。已有显式授权不被覆盖。
4. **结项条件**：唯一的 `finish` 结论生成
   `project.completion = {material: <工单材料>, where: {domain.kind: <类型>, status: <结论>}, writer_roles: [<assignee>]}`。
5. **运行时元数据**：`config.raw["workflow"]` 为规范化后的
   `{material, tasks: {<id>: {assignee, subject, outcomes, on_result, claim, max_claims}}, watchers: {<id>: {material, where, open}}}`，供状态层读取。

## 3. 运行语义

### 3.1 开单

- **值守规则**：一次已确认的状态提交让某条共享记录从「不匹配」变为「匹配」时（新记录匹配也算），在同一事务里创建一张 `open` 类型的工单，`subject` 指向该记录，`subject_revision` 为记录当时的版本；同一事务内登记派工触发发生项。持续匹配的更新（含 `state.update`）不会重复开单；离开后再次进入会再开一张。`state.replace` 会生成新记录编号并作废旧记录；值守判断会把替换后的记录视为同一逻辑记录的延续——若被替换的前一条记录当时也满足条件，就不重复开单。
- **结论流转**：工单从 `pending` 提交为某结论后，若 `on_result[结论]` 指向另一类型，就在同一事务创建下一张工单：继承上一个 `subject` 并钉住该记录**当前**版本，`summary` 取上一张工单的 `status_note.reason`，`parent` 指向上一个工单记录。`finish` 不再开单；`wait` 或未映射的结论不自动开单。
- **手工开单**：有工单材料 `append` 权限的角色可调用
  `task.delegate(rule: <工单类型>, fields: {subject: {material: ..., id: ...}, summary: ...})`；
  操作员也可以直接向工单材料追加记录。角色调用 `task.delegate` 需在 `tools` 中保留它，并在 `permissions` 中获准向工单材料 `append`（或 `replace`）。创建时框架自动填入 `domain.kind`、`domain.status`、`domain.subject_revision`、`domain.dispatch_mode` 与 `domain.max_claims`。

### 3.2 派工与承办

派工沿用现有触发机制：工单进入 `pending` 时登记发生项，按 `assignee` 的名额创建绑定该工单（版本钉住）的实例。实例的初始输入包含工单记录本身，以及按角色读权限裁剪后的 `subject` 记录投影（超过 64 KiB 时只给引用与读取提示）。

权限范围 `records: subject` 表示「本次绑定工单 `domain.subject` 指向的那条记录」。承办角色只能通过它访问该工单针对的记录，不能借机读取同材料的其他记录。承办角色的 `tools` 需保留 `task.reply`（或使用 `tools: all`）；`claim: passive` 的工单由可认领实例组用 `task.available` / `task.claim` 领取，这两个工具同样要在 `tools` 中显式启用。

### 3.3 交付与版本钉住

承办角色用 `task.reply` 提交 `outcomes` 中的结论（可附 `reason`）。提交时：

- 工单记录状态改为该结论，`status_note.reason` 记录理由，`_status_writer` 记录提交角色；触发发生项随之结案。
- 若工单有 `subject`：所针对记录**当前版本**必须仍等于工单的 `subject_revision`；若已被改写，只有当改写者是本次执行自己（同一实例，说明承办者自己推进了工作稿）时才允许提交，否则返回冲突，要求重新送交。这样旧的审核结论不能作用到新稿上。
- 之后按 `on_result` 自动流转（见 3.1）。

只读审核角色没有 `subject` 的写权，因此它看到的版本被钉住；负责改写工作稿的角色在任务内可连续改写，完成后以最新版本交给下一张工单。v1 中改写工作稿请使用 `state.update` 原地更新（记录编号不变、版本号递增）；`state.replace` 会生成新记录编号，工单的 `subject` 绑定不会自动跟随替换链。

### 3.4 结项

`finish` 结论落库后，工单记录满足编译出的 `project.completion`（类型、结论、写入角色都匹配），项目的既有结项判断即成立。

### 3.5 v1 边界

- 每张工单一个承办席位；并行多人独立审核请使用多条工单或现有原生 `triggers` + `join`。
- 值守规则只在配置生效后、由已确认状态提交产生的条件进入时开单，不为启用前已存在的匹配记录补开历史工单；需要时由操作员或获权角色手工开单。
- 工单结论为 `wait` 或未映射时停在结论状态，等待操作员或协调角色重新开单。
- 同一科目在 `finish` 后如再次手工开单，旧完成工单不会被自动作废；如需重新开启，请显式处理旧工单或改用既有 `project.completion` 规则。
- 改写工单 `subject` 请用 `state.update`；`state.replace` 产生新记录编号，工单绑定不跟随替换链。
- 工单承办角色不要设置 `loop.max_cycles`（或设得足够大）：同一实例会按 Flow 循环处理各小节，直到 `task.reply` 提交结论后由触发结案自动收尾；Flow 每跑完一轮会清空步骤会话，因此下一轮第一步仍是新会话。若希望前两步只读，可在步骤 `permissions` 中声明只读的 `tasks`（`{records: bound_record}`）并给 `write: {}`；步骤层若声明 `permissions`，必须同时覆盖它要访问的工单材料，或者干脆省略步骤级 `permissions` 继承角色权限。
- 工作台「任务交接」面板只读展示 `workflow` 的工单与值守摘要；`workflow` 的编辑通过 YAML 编辑器完成，表单式交接卡编辑暂未接入。

## 4. 示例

`examples/paper-handoffs/` 用 `workflow` 重写了「数学论文简化」的链路：

```yaml
workflow:
  tasks:
    simplify_manuscript:
      assignee: simplifier
      subject: manuscript
      outcomes: [submitted, blocked]
      on_result:
        submitted: review_manuscript
        blocked: wait
    review_manuscript:
      assignee: reviewer
      subject: manuscript
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise: simplify_manuscript
        author_input: wait
  watchers:
    new_manuscript:
      material: manuscript
      where: {status: draft}
      open: simplify_manuscript
```

稿件记录只保留科研内容与编辑状态，简化员用 `state.update` 原地保存工作稿；`stage` 这类路由字段消失，所有流转都在工单上留痕。

不需要固定链路的开放工作可以只写工单池，这就是 task-first 写法：

```yaml
workflow:
  tasks:
    help_request:
      assignee: helper
      outcomes: [done, blocked]
      claim: passive
      max_claims: 2
```

`helper` 在可认领实例组中运行，用 `task.available` 查看待领工单、`task.claim` 领取后于下一轮处理，再用 `task.reply` 交回 `done` 或 `blocked`。工单池与交接卡可以在同一份配置里并存，操作员或有权限的角色也可以用 `task.delegate` 手工开单。

## 5. 实现约定（源码）

- `src/cordate/config/workflow.py`：`workflow` 的校验与编译（`compile_workflow`、`grant_workflow_permissions`），以及只读查询辅助 `task_definition`、`watcher_rules`、`task_material`。
- `src/cordate/config/loader.py`：解析并编译 `workflow`；`validate_permissions` 接受 `records: subject`。
- `src/cordate/state/workflow.py`：状态层语义——工单字段补齐与校验、结论流转、值守开单、版本钉住（`follow_up_tickets`、`check_subject_pin`、`ticket_entry` 等）。
- `src/cordate/state/permissions.py`：`records: subject` 的记录范围判定，依赖执行绑定的工单记录。
- `src/cordate/state/api.py`：触发输入附带 `subject` 投影；状态提交时调用值守开单与结论流转（回执中 `workflow_tickets` 列出同事务新开的工单）；创建工单时自动补齐 `subject_revision`、`dispatch_mode`、`max_claims` 并校验类型字段。
- `src/cordate/state/task_results.py`（及 `src/cordate/tools/tasks.py`）：结论提交前的版本钉住检查。
- `src/cordate/runtime/session_prompt.py`：把工单针对的记录投影渲染进触发输入。
- `src/cordate/state/session_access.py`：提示词中解释 `records: subject` 的范围。

---

## English

# Workflow: Work Items and Handoff Cards

Cordate handoffs are written in two common ways, and both can now be combined in one `workflow` section of `agents.yaml`:

- **task-first**: you think "there is a job someone has to do". Each job is a standard work-item record with `kind` (work-item type), `assignee` (the role that does it), `subject` (the material it is about), `summary` (handoff note), and `status` (waiting to be taken, or an outcome).
- **handoff-first**: you think "this thing passes from whom to whom". A handoff card is one type of work item: `assignee` is the receiving role, `outcomes` are the results it may hand back, and `on_result` says which card follows each result. The giver needs no separate `from`: it is the `assignee` of the previous work item, or the watcher / manual entry point.
- **watchers**: reactive work outside the flow. When a source record is confirmed to enter a condition, a work item of the configured type is opened automatically.

All three share one layer of facts: **work-item records**. The kernel is still the existing shared state, role permissions, trigger slots, and execution admission; `workflow` is compiled at load time into native material definitions, trigger rules, role grants, and completion conditions, so authors no longer hand-write those repeated parts.

## 1. Configuration syntax

`workflow` is an optional top-level field of `agents.yaml`:

```yaml
workflow:
  material: tasks            # optional: name of the generated work-item material, default tasks
  tasks:
    simplify_manuscript:     # work-item type ID, also the name of its dispatch rule
      assignee: simplifier   # required: the role that does the work
      subject: manuscript    # optional: the shared material the item is about
      outcomes: [submitted]  # optional: results task.reply may submit, default [done]
      on_result:             # optional: result -> next work item / finish / wait
        submitted: review_manuscript
      claim: active          # optional: active (default, dispatched) or passive (claim pool)
    review_manuscript:
      assignee: reviewer
      subject: manuscript
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise: simplify_manuscript
        author_input: wait
  watchers:                  # optional: watch rules
    new_manuscript:
      material: manuscript
      where: {status: draft} # optional: equality match; omit to require only a valid record
      open: simplify_manuscript
```

### 1.1 `tasks` fields

| Field | Meaning |
| --- | --- |
| `assignee` | Required, an existing role ID. In v1 each work-item type has one seat. |
| `subject` | Optional, a shared material. When a work item is created, `subject` points at a specific record of that material and pins its current version; the assignee reads or rewrites it through `records: subject` permissions. |
| `outcomes` | Optional, a non-empty list of unique strings, default `[done]`. `pending` and `cancelled` are reserved for the work-item lifecycle and cannot be used. The assignee may submit only these results with `task.reply`. |
| `on_result` | Optional; keys must be among this type's `outcomes`; values are another work-item type ID, `finish` (close the project), or `wait` (human handling). Unlisted results behave like `wait`. At most one `finish` result per configuration. |
| `claim` | Optional, `active` (default, dispatched to the assignee) or `passive` (waiting for a qualified instance to claim it with `task.available` / `task.claim`). |
| `max_claims` | Optional, non-negative integer, only with `claim: passive`; the cap on simultaneously live claims for one work item. |

### 1.2 `watchers` fields

| Field | Meaning |
| --- | --- |
| `material` | Required, a shared material. |
| `where` | Optional equality conditions on record fields (dotted paths such as `status` or `domain.stage`); operator objects are not accepted. |
| `open` | Required, the work-item type to open. If that type declares a `subject`, it must be the same as `material`; otherwise the record the watcher matched becomes the work item's `subject`. |

### 1.3 Validation

The loader checks that `workflow` contains only `material`, `tasks`, and `watchers`; that `tasks` is non-empty; that type names, roles, materials, `outcomes`, `on_result` targets, `claim`, and `max_claims` are valid; that no work-item type name collides with an existing `triggers` rule; that `workflow.material` does not collide with an existing material file; that there is at most one `finish` and that it does not appear together with an existing `project.completion`; and that each watcher's `where` fields and `open` type are valid.

## 2. What the compiler produces

`workflow` exists only in the authored source. The loader generates the following in the normalized view (`source_document()` still returns the authored text):

1. **The work-item material** `<material>`: `kind: list`, `initial_status: pending`, `status_values: [pending, cancelled, ...all outcomes]`, plus fixed business fields:
   - `kind`: work-item type (required)
   - `subject`: `record_ref`, the record the item is about
   - `subject_revision`: `integer`, the version of that record when the item was created
   - `summary`: `string`, the handoff note or the previous work item's result reason
   - `parent`: `record_ref`, the work item that produced this one
   - `dispatch_mode`: `active_trigger` / `passive_claim`
   - `max_claims`: integer, optional
2. **Dispatch trigger rules**: one rule per work-item type, named after the type
   ```yaml
   <task_type>:
     material: <work-item material>
     where: {domain.kind: <task_type>, status: pending}
     roles: {<assignee>: 1}
     result: [<outcomes>...]
   ```
3. **Role grants**: every assignee gets read access to the work-item material (`bound_record`, work-item fields only; `all` instead when the role also handles `passive` items so it can see claimable work) and write access (`bound_record`, `actions: [set_status]`, `statuses` being the union of that role's outcomes). Existing explicit grants are never overwritten.
4. **Completion condition**: the single `finish` result produces
   `project.completion = {material: <work-item material>, where: {domain.kind: <type>, status: <result>}, writer_roles: [<assignee>]}`.
5. **Runtime metadata**: `config.raw["workflow"]` holds the normalized
   `{material, tasks: {<id>: {assignee, subject, outcomes, on_result, claim, max_claims}}, watchers: {<id>: {material, where, open}}}` for the state layer.

## 3. Runtime semantics

### 3.1 Opening work items

- **Watchers**: when a confirmed state commit moves a shared record from "not matching" to "matching" (a new matching record counts too), a work item of the `open` type is created in the same transaction, with `subject` pointing at that record and `subject_revision` set to its version at that moment; the dispatch trigger occurrence is registered in the same transaction. Updates that keep matching (including `state.update`) never open a second item; leaving the condition and entering it again opens a new one. `state.replace` creates a new record ID and voids the old record; for watchers the successor is treated as a continuation of the same logical record, so no new item is opened when the replaced predecessor also matched the condition.
- **Result routing**: after a work item moves from `pending` to an outcome, if `on_result[outcome]` names another type, the next work item is created in the same transaction: it inherits the previous `subject` and pins that record's **current** version, `summary` takes the previous item's `status_note.reason`, and `parent` points at the previous work-item record. `finish` opens nothing; `wait` and unmapped outcomes open nothing automatically.
- **Manual opening**: a role with `append` permission on the work-item material may call
  `task.delegate(rule: <work-item type>, fields: {subject: {material: ..., id: ...}, summary: ...})`;
  the role must keep `task.delegate` in `tools` and be granted `append` (or `replace`) on the work-item material. Operators can also append records to the work-item material directly. On creation the framework fills in `domain.kind`, `domain.status`, `domain.subject_revision`, `domain.dispatch_mode`, and `domain.max_claims`.

### 3.2 Dispatch and assignment

Dispatch reuses the existing trigger mechanism: when a work item enters `pending` an occurrence is registered, and an instance bound to that item (version pinned) is created for the `assignee` seat. The instance's initial input contains the work-item record itself plus the `subject` record projection trimmed by the role's read permissions (above 64 KiB only a reference and a read hint are given).

The permission scope `records: subject` means "the record this execution's bound work item points at through `domain.subject`". An assignee can reach only the record its work item is about, never other records of the same material. The assignee's `tools` must keep `task.reply` (or use `tools: all`); work items with `claim: passive` are taken by claimable instance groups through `task.available` / `task.claim`, which must likewise be enabled explicitly in `tools`.

### 3.3 Delivery and version pinning

The assignee submits one of the `outcomes` with `task.reply` (an optional `reason` may be attached). On submission:

- the work-item record's status becomes that outcome, `status_note.reason` stores the reason, `_status_writer` records the submitting role, and the trigger occurrence is closed;
- if the work item has a `subject`: the **current** version of that record must still equal the item's `subject_revision`; if it was rewritten, submission is allowed only when the writer is this very execution (the same instance, meaning the assignee advanced the working draft itself), otherwise a conflict is returned and the item must be resubmitted. This keeps an old review result from landing on a newer draft;
- routing then follows `on_result` (see 3.1).

A read-only reviewer has no write access to the `subject`, so the version it sees is pinned; a role that rewrites the working draft may do so repeatedly within the task and hands the latest version to the next work item. In v1, rewrite working drafts with `state.update` (record ID unchanged, version incremented); `state.replace` creates a new record ID and the work item's `subject` binding does not follow the replacement chain.

### 3.4 Completion

Once a `finish` result is committed, the work-item record satisfies the compiled `project.completion` (type, result, and writer role all match), so the project's existing completion check holds.

### 3.5 v1 boundaries

- One assignee seat per work item; for parallel independent reviews use several work items or native `triggers` plus `join`.
- Watchers open items only for condition entries produced by confirmed state commits after the configuration takes effect; they do not backfill historical items for records that already matched. Open those manually as an operator or an authorized role.
- A `wait` or unmapped outcome leaves the work item at that outcome until an operator or coordinator opens a new one.
- Opening an item manually again for the same subject after `finish` does not automatically void the old completed item; handle the old item explicitly or use an existing `project.completion` rule to reopen.
- Rewrite a work item's `subject` with `state.update`; `state.replace` creates a new record ID and the binding does not follow the replacement chain.
- Do not set `loop.max_cycles` on assignee roles (or set it large enough): the same instance keeps cycling through sections with its Flow until `task.reply` submits a result, and trigger resolution closes it. A Flow clears its step sessions after each round, so step 1 of the next round still starts a fresh session. To keep the first two steps read-only, declare read-only `tasks` (`{records: bound_record}`) plus `write: {}` in the step `permissions`; a step layer that declares `permissions` must also cover the work-item material it accesses, or simply omit step-level `permissions` and inherit the role's.
- The workbench "Task Handoffs" panel shows a read-only summary of `workflow` items and watchers; edit `workflow` through the YAML editor — form-based handoff-card editing is not wired up yet.

## 4. Example

`examples/paper-handoffs/` rewrites the "mathematics paper simplification" chain with `workflow`:

```yaml
workflow:
  tasks:
    simplify_manuscript:
      assignee: simplifier
      subject: manuscript
      outcomes: [submitted, blocked]
      on_result:
        submitted: review_manuscript
        blocked: wait
    review_manuscript:
      assignee: reviewer
      subject: manuscript
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise: simplify_manuscript
        author_input: wait
  watchers:
    new_manuscript:
      material: manuscript
      where: {status: draft}
      open: simplify_manuscript
```

The manuscript record keeps only research content and editorial status; the simplifier saves its working draft in place with `state.update`. Routing fields such as `stage` are gone, and every transition is recorded on work items.

Open work that does not need a fixed chain can be written as a task-first pool:

```yaml
workflow:
  tasks:
    help_request:
      assignee: helper
      outcomes: [done, blocked]
      claim: passive
      max_claims: 2
```

The `helper` runs in a claimable instance group, lists pending items with `task.available`, claims one with `task.claim`, handles it in the following round, and replies with `done` or `blocked`. Pools and handoff cards can coexist in one configuration, and an operator or an authorized role can still open an item manually with `task.delegate`.

## 5. Implementation notes (source)

- `src/cordate/config/workflow.py`: validation and compilation (`compile_workflow`, `grant_workflow_permissions`), plus read-only helpers `task_definition`, `watcher_rules`, and `task_material`.
- `src/cordate/config/loader.py`: parses and compiles `workflow`; `validate_permissions` accepts `records: subject`.
- `src/cordate/state/workflow.py`: state-layer semantics — work-item field completion and validation, result routing, watcher opening, and version pinning (`follow_up_tickets`, `check_subject_pin`, `ticket_entry`, and so on).
- `src/cordate/state/permissions.py`: record-scope checks for `records: subject`, based on the work item bound to the execution.
- `src/cordate/state/api.py`: trigger input carries the `subject` projection; state commits invoke watcher opening and result routing (the receipt's `workflow_tickets` lists work items opened in the same transaction); work-item creation fills in `subject_revision`, `dispatch_mode`, and `max_claims` and validates type fields.
- `src/cordate/state/task_results.py` (and `src/cordate/tools/tasks.py`): version-pinning checks before a result is submitted.
- `src/cordate/runtime/session_prompt.py`: renders the work item's subject projection into the trigger input.
- `src/cordate/state/session_access.py`: explains the `records: subject` scope in prompts.
