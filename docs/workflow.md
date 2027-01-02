# 工作流：工单与交接卡

Cordate 的任务交接有两种常见写法，现在可以在同一份 `agents.yaml` 的 `workflow` 段里组合使用：

- **task-first（工单优先）**：脑子里先想到「有一件活要有人干」。每件活是一条标准工单记录：`kind`（工单类型）、`assignee`（承办角色）、`subject`（针对哪份材料）、`summary`（交接说明）、`status`（待承接或某个结论）。
- **handoff-first（交接优先）**：脑子里先想到「这份东西从谁手里交给谁」。一张交接卡就是一类工单：`assignee` 是接手方，`outcomes` 是交回什么结论，`on_result` 写每种结论之后交给哪张卡。交出方不必另写 `from`：它是上一张工单的 `assignee`，或值守规则 / 手工开单的入口。
- **watchers（值守规则）**：流程外的响应式工作。源记录确认进入条件时，自动开一张指定类型的工单。

三者共用同一层事实：**工单记录**。内核仍是现有的共享状态、角色权限、触发名额与执行准入；`workflow` 在加载时被编译成原生的材料定义、触发规则、角色授权和结项条件，作者不需要再手写这些重复部分。

`workflow` 现已升级为**任务契约**：每类工单可以声明 `title`、`description`、`input` / `output` 字段契约（含记录引用的 `pin`），`on_result` 可以使用带 `map` 的对象路由；`task.reply` 可以同时提交结构化 `output`，由框架按契约校验并与状态更新原子写入工单，再按 `map` 自动写入下一张工单的 `domain.input`。

> 说明：本节描述的是工单与交接链层，仍作为框架能力保留，但**当前参考模板均已不使用 `workflow`**：Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、三套团队模板及两个论文模板都已迁移到 `agents.yaml` 顶层 `tasks`（不编译触发器/watcher、不做父子任务树）；核心 `research`/`api` 等保留原生 flow/proposal 示例。`tasks` 有独立的系统生命周期、业务阶段/结果/去向与可变优先级；见[配置入门](configuration.md)和[任务中心](task-center.md)。两套机制可以并存，但同一材料名不能同时归 `workflow` 和 `tasks` 所有；旧 `workflow` 行为保持不变。

## 1. 配置语法

`workflow` 是 `agents.yaml` 的可选顶层字段：

```yaml
workflow:
  material: tasks            # 可选：生成的工单材料名，默认 tasks
  tasks:
    simplify_manuscript:     # 工单类型标识，同时是派工规则名
      title: 简化论文稿件      # 可选：非空，最长 240 字符
      description: 按节简化稿件，并在送审时说明本次改完的范围与审核重点。
      assignee: simplifier   # 必填：承办角色
      subject: manuscript    # 可选：工单针对的共享材料
      input:                 # 可选：工单输入字段契约
        review_focus:
          type: string
          required: false
          description: 审核员要求的返修重点；首轮开单时可省略。
      output:                # 可选：工单输出字段契约
        completion_note:
          type: string
          required: true
          description: 本次改完的范围、已核对步骤与送审说明；blocked 时写明待决事项。
      outcomes: [submitted, blocked]  # 可选：task.reply 可提交的结论，默认 [done]
      on_result:             # 可选：结论 → 下一张工单 / finish / wait
        submitted:
          task: review_manuscript
          map:
            editor_note: output.completion_note
        blocked: wait
      claim: active          # 可选：active（默认，自动派工）或 passive（待认领池）
    review_manuscript:
      title: 独立审核论文稿件
      description: 独立核对整稿的数学论证与引文，并提交可追溯的审核结论。
      assignee: reviewer
      subject: manuscript
      input:
        editor_note:
          type: string
          required: true
          description: 简化员随本次送审提交的交接说明，由上一张工单映射写入。
      output:
        finding:
          type: string
          required: true
          description: 本轮审核发现；accepted、revise 与 author_input 都要提交。
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise:
          task: simplify_manuscript
          map:
            review_focus: output.finding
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
| `subject` | 可选，一份共享材料。每张工单最多一个 `subject`；创建工单时把 `subject` 指向该材料的具体记录，并钉住其当前版本；承办角色通过 `records: subject` 的权限读取或改写它。新配置也可以在 `input` 的 `record_ref` 字段上写 `subject: true` 声明主目标，由框架派生同样的行为；两种写法不能同时声明。 |
| `title` | 可选，非空字符串，最长 240 字符；任务中心和工作台显示的任务标题，省略时回退为工单类型标识。 |
| `description` | 可选，非空字符串；说明该任务类型要做什么，供任务中心展示。 |
| `guide` | 可选，非空字符串（可写多行 Markdown）；配置者写给该任务类型承办者的「用户 Guide」。不写入工单材料，只在绑定执行时注入模型可见的任务契约段落，并显示在任务中心。 |
| `input` | 可选，字段名到字段定义的映射，声明该任务的输入契约；创建工单时校验并写入 `domain.input`。省略或写 `null` 表示不声明输入契约。字段定义见 1.2。 |
| `output` | 可选，字段名到字段定义的映射，声明该任务的输出契约；只能由绑定执行在 `task.reply` 时提交，校验后写入 `domain.output`。省略或写 `null` 表示不要求结构化输出，承办者用自身工具完成工作并只用 `task.reply` 提交结论、理由与证据引用。字段定义见 1.2。 |
| `outcomes` | 可选，非空且不重复的字符串列表，默认 `[done]`。不能使用 `pending`、`cancelled`（工单生命周期的保留状态）。承办角色用 `task.reply` 只能提交这些结论。 |
| `on_result` | 可选，键必须是本类型的 `outcomes` 之一；值可以是下一张工单的类型标识、`finish`（结项）、`wait`（等待人工处理），或对象 `{task, map}`。全配置最多一个 `finish` 结论；未列出的结论等同 `wait`。对象形式的 `task` 必须指向已声明工单类型，`map` 的键必须在目标工单类型的 `input` 中声明，来源路径支持 `input.<field>`、`output.<field>`、`result`、`reason`、`subject`、`parent`。 |
| `claim` | 可选，`active`（默认，直接派给承办角色）或 `passive`（等待有资格的实例用 `task.available` / `task.claim` 认领）。 |
| `max_claims` | 可选，非负整数，仅 `claim: passive` 时可用；同一工单同时有效的认领上限。 |

### 1.2 `input` / `output` 字段定义

`input` 与 `output` 都是「字段名 -> 字段定义」的映射，字段名遵循材料业务字段命名规则。每个字段定义支持：

| 键 | 说明 |
| --- | --- |
| `type` | 必填：`string`、`integer`、`number`、`boolean`、`array`、`object`、`record_ref`。 |
| `description` | 必填，非空字符串，说明字段含义与填写要求。 |
| `required` | 可选布尔值，默认 `false`。`input` 的必填字段在创建工单时必须提供；`output` 的必填字段在 `task.reply` 时必须提交。 |
| `items` | 数组字段必填，元素类型为 `string`、`integer`、`number`、`boolean`、`object` 或 `record_ref`。 |
| `enum` | 可选，非空且不重复的允许值列表。 |
| `minimum` / `maximum` | 可选，`integer` / `number` 的取值上下界。 |
| `minLength` / `maxLength` | 可选，字符串长度上下界。 |
| `minItems` / `maxItems` / `uniqueItems` | 可选，数组长度上下界与是否禁止重复项。 |
| `reference_where` | 可选，仅用于 `record_ref` 字段或元素为 `record_ref` 的数组；按引用条件筛选可引用的记录（语法同状态材料的引用字段条件）。 |
| `pin` | 可选布尔值，仅用于 `input` 中的 `record_ref` 字段；`true` 表示创建工单时把该引用当时的版本写入 `domain.pins`。`output` 不支持 `pin`。 |
| `subject` | 可选布尔值，仅用于 `input` 中的 `record_ref` 字段；`true` 表示该字段是任务的唯一主目标记录。框架会把它派生为 `domain.subject` / `domain.subject_revision`，让 `records: subject` 权限、目标记录投影、版本钉住、自动路由继承和任务中心标的展示继续生效。每个任务类型最多一个，不能与任务级 `subject` 同时声明，也不能同时写 `pin: true`。 |

`input` 规则在创建工单（值守开单、`task.delegate` 或直接向工单材料追加）时校验：必须是对象，拒绝未声明字段、缺少必填字段、错误类型和违反约束的值；校验通过后写入 `domain.input`。创建工单时不能提交非空 `output`；输出只在绑定执行于 `task.reply` 提交结论时写入。

`pin: true` 的输入引用在创建工单时把 `material`、`id` 与 `revision` 记录到 `domain.pins`（例如 `domain.pins.source = {material: manuscript, id: ..., revision: 1}`）。承办执行提交结论时，被钉住的记录必须仍有效且版本等于钉住版本；外部改写或作废会返回冲突并要求重新送交，若改写者正是本次执行自己则仍允许提交（与 `subject` 的钉住规则一致）。

`input` 中的主目标写法：

```yaml
review_manuscript:
  assignee: reviewer
  input:
    manuscript:
      type: record_ref
      required: true
      subject: true
      description: 本次要审阅的稿件。
```

这样任务类型不再需要顶层 `subject`；创建工单时 `domain.input.manuscript` 被校验，并自动派生 `domain.subject` 与 `domain.subject_revision`。值守或自动路由已经携带的工单 `subject` 会在校验前自动填入这个字段；审核/改写权限、过期检查和任务中心的标的记录展示与顶层 `subject` 完全一致。`summary` 不再是承载交接数据的必要字段：新任务可以用 `input` 字段加 `on_result.map` 传递说明；现有自动路由仍会把上一张工单的 `reason` 写入 `domain.summary` 供沿用旧写法的任务使用。

### 1.3 `watchers` 字段

| 字段 | 说明 |
| --- | --- |
| `material` | 必填，一份共享材料。 |
| `where` | 可选，记录字段的等值条件（点分路径，如 `status`、`domain.stage`）；不接受运算符对象。 |
| `open` | 必填，要开的工单类型。该类型若声明了 `subject`，必须与 `material` 相同；未声明时，值守命中的记录就是工单的 `subject`。 |

值守规则开单时写入 `kind`、`subject`、`subject_revision` 与派工字段；如果目标类型的 `input` 中有 `subject: true` 的主目标字段，框架会把命中的来源记录填入该字段并派生同样的 `subject` / `subject_revision`。其余输入字段不会根据命中记录自动构造或补齐 `domain.input`。因此值守自动开出的工单类型如果需要其他必填输入，应把那些字段声明为可选（`required: false`），或改由操作员 / 获权角色用 `task.delegate` / `state.append` 手工开单并显式提供必填输入。上面的 `simplify_manuscript.input.review_focus` 就是可选字段。

### 1.4 校验

加载配置时检查：`workflow` 只含 `material`、`tasks`、`watchers`；`tasks` 非空；类型名、角色、材料、`outcomes`、`on_result` 目标、`claim`、`max_claims` 合法；`title` 非空且不超过 240 字符、`description` 与 `guide` 非空；`input` / `output` 省略或为 `null` 时视为未声明，声明时字段名、类型、`description`、`required`、`items`、`reference_where`、`pin`、`subject` 及 JSON Schema 约束合法；`pin` 与 `subject` 只能用于 `input` 的 `record_ref`，每个任务类型最多一个 `subject: true`，且不能与顶层 `subject` 或 `pin: true` 同时声明；`on_result` 对象只含 `task` / `map`，`map` 的目标字段已在目标工单类型的 `input` 中声明，来源只引用当前工单已声明的 `input.<field>` / `output.<field>` 或 `result` / `reason` / `subject` / `parent`；工单类型名不能与现有 `triggers` 重名；`workflow.material` 不能与已有材料文件重名；`finish` 最多一个，且不能与已有的 `project.completion` 同时出现；watcher 的 `where` 字段与 `open` 类型合法。

## 2. 编译结果

`workflow` 只存在于作者源文件。加载器在规范化视图里生成以下内容（`source_document()` 仍返回作者原文）：

1. **工单材料** `<material>`：`kind: list`、`initial_status: pending`、`status_values: [pending, cancelled, ...全部结论]`，以及原有固定业务字段：
   - `kind`：工单类型（必填）
   - `subject`：`record_ref`，工单针对的记录
   - `subject_revision`：`integer`，创建工单时所针对记录的版本
   - `summary`：`string`，交接说明或上一张工单的结论理由
   - `parent`：`record_ref`，产生本工单的上一张工单
   - `dispatch_mode`：`active_trigger` / `passive_claim`
   - `max_claims`：整数，可选
   仅当有任务类型声明对应契约时，才在固定字段之后追加可选对象字段：
   - `input`：工单输入；任一任务类型声明 `input` 时生成。
   - `output`：工单输出；任一任务类型声明 `output` 时生成。
   - `pins`：框架写入的输入引用钉住版本；任一任务类型在 `input` 中声明 `pin: true` 的 `record_ref` 时生成。
2. **派工触发规则**：每个工单类型生成同名规则
   ```yaml
   <task_type>:
     material: <工单材料>
     where: {domain.kind: <task_type>, status: pending}
     roles: {<assignee>: 1}
     result: [<outcomes>...]
   ```
3. **角色授权**：为每个承办角色补充工单材料的读权（`bound_record`，仅限工单字段；若该角色承担 `passive` 工单则为 `all` 以便查看可认领任务）和写权（`bound_record`，`actions: [set_status]`，`statuses` 为本角色各类工单结论的并集）。读字段在固定字段之外，按实际声明追加 `domain.input`、`domain.output`、`domain.pins`；`domain.dispatch_mode` 与 `domain.max_claims` 属于派工专用字段，保留给运行器和操作员投影，不自动授予承办角色。已有显式授权不被覆盖。
4. **结项条件**：唯一的 `finish` 结论生成
   `project.completion = {material: <工单材料>, where: {domain.kind: <类型>, status: <结论>}, writer_roles: [<assignee>]}`。
5. **运行时元数据**：`config.raw["workflow"]` 为规范化后的
   `{material, tasks: {<id>: {assignee, subject, outcomes, on_result, claim, max_claims, title?, description?, guide?, input?, output?}}, watchers: {<id>: {material, where, open}}}`，供状态层和任务中心读取。`on_result` 的字符串项保持原字符串，对象项规范化为 `{task, map}`。

## 3. 运行语义

### 3.1 开单

- **值守规则**：一次已确认的状态提交让某条共享记录从「不匹配」变为「匹配」时（新记录匹配也算），在同一事务里创建一张 `open` 类型的工单，`subject` 指向该记录，`subject_revision` 为记录当时的版本；若该类型把主目标声明在 `input` 中（`subject: true`），同一值也会填入该字段并在校验前派生 `subject`。同一事务内登记派工触发发生项。除主目标输入外，值守开单不会自动填 `required` 输入，见 1.3。持续匹配的更新（含 `state.update`）不会重复开单；离开后再次进入会再开一张。`state.replace` 会生成新记录编号并作废旧记录；值守判断会把替换后的记录视为同一逻辑记录的延续——若被替换的前一条记录当时也满足条件，就不重复开单。
- **手工开单**：有工单材料 `append` 权限的角色可调用
  `task.delegate(rule: <工单类型>, fields: {subject: {material: ..., id: ...}, summary: ..., input: {...}})`；
  操作员也可以直接向工单材料追加带 `domain.kind` 与 `domain.input` 的记录。`input` 按该类型契约校验；有 `pin: true` 引用时框架自动把钉住版本写入 `domain.pins`。角色调用 `task.delegate` 需在 `tools` 中保留它，并在 `permissions` 中获准向工单材料 `append`（或 `replace`）。创建时框架自动填入 `domain.kind`、`domain.subject_revision`、`domain.dispatch_mode` 与 `domain.max_claims`，且不接受非空 `domain.output`。
- **结论流转**：工单从 `pending` 提交为某结论后，若 `on_result[结论]` 指向另一类型（字符串或 `{task, map}`），就在同一事务创建下一张工单：继承上一个 `subject` 并钉住该记录**当前**版本，`summary` 取上一张工单的 `status_note.reason`，`parent` 指向上一个工单记录。若路由带 `map`，框架按来源路径（本次提交后的 `domain.input` / `domain.output`、`result`、`reason`、`subject`、`parent`）生成下一张工单的 `domain.input`；映射目标字段必须在目标类型 `input` 中已声明，来源缺失会使本次提交失败，不会留下半成品工单。未在 `map` 中列出的字段不会自动继承。`finish` 不再开单；`wait` 或未映射的结论不自动开单。

### 3.2 派工与承办

派工沿用现有触发机制：工单进入 `pending` 时登记发生项，按 `assignee` 的名额创建绑定该工单（版本钉住）的实例。实例的初始输入包含工单记录本身，以及按角色读权限裁剪后的 `subject` 记录投影（超过 64 KiB 时只给引用与读取提示）。承办角色可在读权限范围内读取工单的 `domain.input` 与 `domain.output`。

绑定工单的执行还会在触发消息中收到一段脱敏的任务契约摘要：当前任务类型的 `title`、`description`、`output` 字段摘要（字段名、类型、是否必填、说明、枚举值）和 `guide`。`guide` 只是配置者填写的补充指导，不参与资格判断，也不替代程序校验；摘要不包含 `assignee`、`on_result`、`map`、`dispatch_mode`、`max_claims`、认领或席位信息。未配置这些内容时省略该段落。

权限范围 `records: subject` 表示「本次绑定工单 `domain.subject` 指向的那条记录」。承办角色只能通过它访问该工单针对的记录，不能借机读取同材料的其他记录。承办角色的 `tools` 需保留 `task.reply`（或使用 `tools: all`）；`claim: passive` 的工单由可认领实例组用 `task.available` / `task.claim` 领取，这两个工具同样要在 `tools` 中显式启用。

### 3.3 交付、结构化输出与版本钉住

承办角色用 `task.reply` 提交 `outcomes` 中的结论，可附 `reason` 与结构化 `output`。提交时：

- 只有绑定到该工单的执行可以通过 `task.reply` 提交 `output`；其他调用方或非工单材料会被拒绝。多人独立结论不支持 `output`。
- 若该工单类型声明了 `output` 契约，`output` 必须是对象，并满足必填字段、已声明字段、类型和约束要求；缺少必填输出、出现未声明字段或取值不符时整次提交被拒绝，工单保持原状态，也不会写入 `output` 或状态说明。未声明 `output` 契约的类型不接受非空 `output`。
- 校验通过后，工单状态、`status_note.reason`、`_status_writer` 与 `domain.output` 在同一事务原子写入；触发发生项随之结案。
- 若工单有 `subject`：所针对记录**当前版本**必须仍等于工单的 `subject_revision`；若已被改写，只有当改写者是本次执行自己（同一实例，说明承办者自己推进了工作稿）时才允许提交，否则返回冲突，要求重新送交。这样旧的审核结论不能作用到新稿上。
- 若工单 `input` 声明了 `pin: true` 的 `record_ref`：钉住引用必须仍有效且版本等于创建工单时记录的版本；外部改写或作废返回冲突，同一执行自己更新该记录仍允许提交。
- 之后按 `on_result` 自动流转：字符串目标直接开下一张工单，对象路由额外应用 `map` 生成下一张工单的 `domain.input`（见 3.1）。

只读审核角色没有 `subject` 的写权，因此它看到的版本被钉住；负责改写工作稿的角色在任务内可连续改写，完成后以最新版本交给下一张工单。v1 中改写工作稿请使用 `state.update` 原地更新（记录编号不变、版本号递增）；`state.replace` 会生成新记录编号，工单的 `subject` 绑定不会自动跟随替换链。

### 3.4 结项

`finish` 结论落库后，工单记录满足编译出的 `project.completion`（类型、结论、写入角色都匹配），项目的既有结项判断即成立。

### 3.5 v1 边界

- 现在可以自定义 `input` / `output` 字段契约，并使用 `pin` 与 `on_result.map`；仍保留的边界是：每类工单一个承办席位，每张工单最多一个 `subject`，并行多人独立审核请使用多条工单或现有原生 `triggers` + `join`。
- `on_result.map` 只接受 `input.<field>`、`output.<field>`、`result`、`reason`、`subject`、`parent` 六类来源；目标字段必须已在目标工单 `input` 中声明；`map` 不会隐式继承未列出的字段。
- 值守规则开单时只会把命中的来源记录自动填入声明了 `subject: true` 的主目标输入字段，其余 `required` 输入不会自动填；要让值守自动开单可执行，请把其他输入字段设为可选，或改用手工 / `task.delegate` 开单显式传入 `input`。
- `pin: true` 只支持 `input` 中的 `record_ref` 字段，`output` 字段不支持 `pin`；多人独立结论（独立结果记录）不支持 `output`。
- 值守规则只在配置生效后、由已确认状态提交产生的条件进入时开单，不为启用前已存在的匹配记录补开历史工单；需要时由操作员或获权角色手工开单。
- 工单结论为 `wait` 或未映射时停在结论状态，等待操作员或协调角色重新开单。
- 同一科目在 `finish` 后如再次手工开单，旧完成工单不会被自动作废；如需重新开启，请显式处理旧工单或改用既有 `project.completion` 规则。
- 改写工单 `subject` 请用 `state.update`；`state.replace` 产生新记录编号，工单绑定不跟随替换链。
- 工单承办角色不要设置 `loop.max_cycles`（或设得足够大）：同一实例会按 Flow 循环处理各小节，直到 `task.reply` 提交结论后由触发结案自动收尾；Flow 每跑完一轮会清空步骤会话，因此下一轮第一步仍是新会话。若希望前两步只读，可在步骤 `permissions` 中声明只读的 `tasks`（`{records: bound_record}`）并给 `write: {}`；步骤层若声明 `permissions`，必须同时覆盖它要访问的工单材料，或者干脆省略步骤级 `permissions` 继承角色权限。
- 任务中心展示工单契约与实际交接数据；`workflow` 的编辑仍通过 YAML 编辑器完成，表单式交接卡编辑暂未接入。

## 4. 示例

以下是 `workflow` 任务契约的通用语法示例（类型名沿用早期论文简化场景）。`paper-handoffs` 与 `paper-simplification` 现均已迁移到顶层 `tasks:`，不再包含 `workflow` 或 watcher；核心 `research`/`api` 等也未使用这段示例。该示例只说明 `workflow` 的 `input`/`output`/`pin`/`on_result.map` 机制，当前论文模板见[数学论文简化](../examples/paper-simplification/README.md)与[工单与交接卡](../examples/paper-handoffs/README.md)。

```yaml
workflow:
  tasks:
    simplify_manuscript:
      title: 简化论文稿件
      description: 按节简化稿件；提交送审时说明本次改完的范围、已核对步骤与审核重点。
      guide: 优先做影响结论的实质简化；不要为了缩短而删掉必要假设、量词和边界情形。
      assignee: simplifier
      input:
        manuscript:
          type: record_ref
          required: true
          subject: true
          description: 本次要处理的论文稿件。
        review_focus:
          type: string
          required: false
          description: 审核员要求的返修重点；退修时由上一张审核工单的 finding 映射写入。
      output:
        completion_note:
          type: string
          required: true
          description: 本次改完的范围、已核对的关键步骤与引文，以及需要审核员重点核对的地方；blocked 时写明待决事项。
      outcomes: [submitted, blocked]
      on_result:
        submitted:
          task: review_manuscript
          map:
            editor_note: output.completion_note
        blocked: wait
    review_manuscript:
      title: 独立审核论文稿件
      description: 以独立审核员身份核对整稿的数学论证与引文，并提交可追溯的审核结论。
      guide: 独立核对数学论证与引文；简化员的交接说明只作送审背景，不作为正确性依据。
      assignee: reviewer
      input:
        manuscript:
          type: record_ref
          required: true
          subject: true
          description: 本次送审的论文稿件。
        editor_note:
          type: string
          required: true
          description: 简化员随本次送审提交的交接说明，由上一张工单的 output.completion_note 映射写入。
      output:
        finding:
          type: string
          required: true
          description: 本轮审核发现；accepted、revise 与 author_input 都要提交。
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise:
          task: simplify_manuscript
          map:
            review_focus: output.finding
        author_input: wait
  watchers:
    new_manuscript:
      material: manuscript
      where: {status: draft}
      open: simplify_manuscript
```

在这个通用示例中，稿件记录只保留科研内容与编辑状态，简化员用 `state.update` 原地保存工作稿；`stage` 这类路由字段消失，所有流转都在工单上留痕。送审时 `output.completion_note` 自动写入审核工单的 `domain.input.editor_note`，退修时审核的 `output.finding` 自动写入新简化工单的 `domain.input.review_focus`；任务中心可查看两个任务类型的 `title`、`description`、`input_schema`、`output_schema`、实际 `input` / `output`、`routes`（含 `map`）与 `input_pins`。

不需要固定链路的开放工作可以只写工单池，这就是 task-first 写法（`input` / `output` 都可以省略，保持原有固定字段工单的行为）：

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

- `src/cordate/config/workflow.py`：`workflow` 的校验与编译（`compile_workflow`、`grant_workflow_permissions`），包括 `title` / `description`、`input` / `output` 字段契约、`pin`、`on_result` 对象与 `map` 校验，以及只读查询辅助 `task_definition`、`watcher_rules`、`task_material`。
- `src/cordate/config/loader.py`：解析并编译 `workflow`；`validate_permissions` 接受 `records: subject`。
- `src/cordate/state/workflow.py`：状态层语义——开单时输入校验与 `domain.pins` 生成（`validate_entry`）、结论输出校验（`validate_output`）、结论流转与 `map` 解析（`_route_value`、`follow_up_tickets`）、值守开单与版本钉住（`check_subject_pin`、`check_pins`、`ticket_entry` 等）。
- `src/cordate/state/permissions.py`：`records: subject` 的记录范围判定，依赖执行绑定的工单记录。
- `src/cordate/state/api.py`：触发输入附带 `subject` 投影；状态提交时校验并原子写入 `domain.output`，调用值守开单与结论流转（回执中 `workflow_tickets` 列出同事务新开的工单）；创建工单时自动补齐 `subject_revision`、`dispatch_mode`、`max_claims` 并校验输入契约。
- `src/cordate/state/task_results.py`（及 `src/cordate/tools/tasks.py`）：结论提交前的版本钉住检查；`task.reply` 把 `output` 传给工单状态提交。
- `src/cordate/task_center.py`：任务中心投影 `workflow` 视图，包含 `title`、`description`、`input_schema`、`output_schema`、实际 `input` / `output`、`routes`（含 `map`）与 `input_pins`（钉住版本、当前版本与 stale 状态）。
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

`workflow` has now been upgraded to a **task contract**: each work-item type may declare `title`, `description`, and `input` / `output` field contracts (including record-reference `pin`), `on_result` may use object routes with `map`, and `task.reply` may submit structured `output` that the framework validates, writes atomically with the status update, and maps automatically into the next work item's `domain.input`.

> Note: this document describes the work-item / handoff-chain layer. The newer flat task-collaboration system uses the top-level `tasks` block in `agents.yaml` (it compiles no triggers or watchers and has no parent/child task tree): tasks carry separate system lifecycle, business stages/results/routes, and mutable priorities. See [configuration](configuration.md) and [Task Center](task-center.md). Both mechanisms may coexist, but one material name cannot be owned by both `workflow` and `tasks`; existing `workflow` behavior is unchanged.

## 1. Configuration syntax

`workflow` is an optional top-level field of `agents.yaml`:

```yaml
workflow:
  material: tasks            # optional: name of the generated work-item material, default tasks
  tasks:
    simplify_manuscript:     # work-item type ID, also the name of its dispatch rule
      title: Simplify manuscript  # optional: non-empty, at most 240 characters
      description: Simplify the manuscript section by section and state the revised scope and review focus on handoff.
      assignee: simplifier   # required: the role that does the work
      subject: manuscript    # optional: the shared material the item is about
      input:                 # optional: work-item input field contract
        review_focus:
          type: string
          required: false
          description: Revision focus requested by the reviewer; may be omitted on the first item.
      output:                # optional: work-item output field contract
        completion_note:
          type: string
          required: true
          description: Scope revised, checked steps and review note; state open issues when blocked.
      outcomes: [submitted, blocked]  # optional: results task.reply may submit, default [done]
      on_result:             # optional: result -> next work item / finish / wait
        submitted:
          task: review_manuscript
          map:
            editor_note: output.completion_note
        blocked: wait
      claim: active          # optional: active (default, dispatched) or passive (claim pool)
    review_manuscript:
      title: Independently review manuscript
      description: Independently verify the mathematics and citations of the whole manuscript and submit a traceable review outcome.
      assignee: reviewer
      subject: manuscript
      input:
        editor_note:
          type: string
          required: true
          description: Handoff note from the simplifier, mapped from the preceding work item.
      output:
        finding:
          type: string
          required: true
          description: Review finding; required for accepted, revise, and author_input.
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise:
          task: simplify_manuscript
          map:
            review_focus: output.finding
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
| `subject` | Optional, a shared material. Each work item has at most one `subject`; when the item is created, `subject` points at a specific record of that material and pins its current version; the assignee reads or rewrites it through `records: subject` permissions. New configurations may instead declare the primary target on an `input` `record_ref` field with `subject: true`, which derives the same behavior; the two forms cannot be combined. |
| `title` | Optional non-empty string of at most 240 characters; task title shown in the Task Center and workbench. Falls back to the work-item type ID when omitted. |
| `description` | Optional non-empty string describing what this work-item type does; shown in the Task Center. |
| `guide` | Optional non-empty string (Markdown allowed); operator-authored "User Guide" for assignees of this work-item type. It is not stored in the work-item record; it is injected into the model-facing task-contract section when an execution is bound and shown in the Task Center. |
| `input` | Optional map from field name to field definition declaring the task's input contract; validated at work-item creation and stored in `domain.input`. Omit it or write `null` to declare no input contract. See 1.2. |
| `output` | Optional map from field name to field definition declaring the task's output contract; only the bound execution may supply it through `task.reply`, and it is stored in `domain.output` after validation. Omit it or write `null` for no structured-output requirement; the assignee then works with its own tools and submits only the outcome, reason, and evidence references through `task.reply`. See 1.2. |
| `outcomes` | Optional, a non-empty list of unique strings, default `[done]`. `pending` and `cancelled` are reserved for the work-item lifecycle and cannot be used. The assignee may submit only these results with `task.reply`. |
| `on_result` | Optional; keys must be among this type's `outcomes`; values are another work-item type ID, `finish` (close the project), `wait` (human handling), or an object `{task, map}`. At most one `finish` result per configuration; unlisted results behave like `wait`. Object-form `task` must name a declared work-item type, `map` keys must be declared in the target type's `input`, and source paths may be `input.<field>`, `output.<field>`, `result`, `reason`, `subject`, or `parent`. |
| `claim` | Optional, `active` (default, dispatched to the assignee) or `passive` (waiting for a qualified instance to claim it with `task.available` / `task.claim`). |
| `max_claims` | Optional, non-negative integer, only with `claim: passive`; the cap on simultaneously live claims for one work item. |

### 1.2 `input` / `output` field definitions

Both `input` and `output` map field names to field definitions; field names follow the material business-field naming rules. Each definition supports:

| Key | Meaning |
| --- | --- |
| `type` | Required: `string`, `integer`, `number`, `boolean`, `array`, `object`, or `record_ref`. |
| `description` | Required non-empty string explaining the field and how to fill it. |
| `required` | Optional boolean, default `false`. Required `input` fields must be supplied when a work item is created; required `output` fields must be supplied in `task.reply`. |
| `items` | Required for array fields; item type is `string`, `integer`, `number`, `boolean`, `object`, or `record_ref`. |
| `enum` | Optional non-empty list of unique allowed values. |
| `minimum` / `maximum` | Optional bounds for `integer` / `number`. |
| `minLength` / `maxLength` | Optional string length bounds. |
| `minItems` / `maxItems` / `uniqueItems` | Optional array length bounds and duplicate prohibition. |
| `reference_where` | Optional, only for `record_ref` fields or arrays whose items are `record_ref`; filters referenceable records with the same condition syntax as state-material reference fields. |
| `pin` | Optional boolean, only for `record_ref` fields in `input`; `true` records the referenced version at work-item creation in `domain.pins`. `output` does not support `pin`. |
| `subject` | Optional boolean, only for `record_ref` fields in `input`; `true` designates the task's single primary target. The framework derives `domain.subject` / `domain.subject_revision` from it, preserving `records: subject` access, target projection, version pinning, automatic route inheritance, and Task Center subject display. At most one per task type; it cannot be combined with the task-level `subject` or with `pin: true`. |

`input` is validated when a work item is created (by a watcher, `task.delegate`, or direct append to the work-item material): it must be an object, and undeclared fields, missing required fields, wrong types, and constraint violations are rejected; valid input is stored in `domain.input`. A non-empty `output` cannot be submitted at creation; output is written only when the bound execution submits a result through `task.reply`.

For an input reference with `pin: true`, work-item creation stores `material`, `id`, and `revision` in `domain.pins` (for example `domain.pins.source = {material: manuscript, id: ..., revision: 1}`). When the assignee submits a result, the pinned record must still be active and at the pinned revision; an external rewrite or invalidation returns a conflict and requires resubmission, while an update written by this very execution is still accepted (the same pinning rule as `subject`).

A primary target can also be declared inside `input`:

```yaml
review_manuscript:
  assignee: reviewer
  input:
    manuscript:
      type: record_ref
      required: true
      subject: true
      description: Manuscript under review.
```

The task type no longer needs a top-level `subject`: creation validates `domain.input.manuscript` and derives `domain.subject` and `domain.subject_revision`. A subject already carried by a watcher or automatic route is copied into this field before validation; scoped access, stale checks, and Task Center subject projection behave identically to the top-level form. `summary` is no longer required to carry handoff text: new tasks can use `input` fields plus `on_result.map`; automatic routing still copies the previous reason into `domain.summary` for legacy-style tasks.

### 1.3 `watchers` fields

| Field | Meaning |
| --- | --- |
| `material` | Required, a shared material. |
| `where` | Optional equality conditions on record fields (dotted paths such as `status` or `domain.stage`); operator objects are not accepted. |
| `open` | Required, the work-item type to open. If that type declares a `subject`, it must be the same as `material`; otherwise the record the watcher matched becomes the work item's `subject`. |

Watcher opening writes `kind`, `subject`, `subject_revision`, and dispatch fields. If the type declares a primary target in `input` (`subject: true`), the matched record is copied into that input field and derives the same `subject` / `subject_revision`. Other input fields are not constructed from the matched record. Therefore, keep additional required fields optional (`required: false`) for watcher-opened types or open the item manually with `task.delegate` / `state.append` and supply required input explicitly. `simplify_manuscript.input.review_focus` above is optional for this reason.

### 1.4 Validation

The loader checks that `workflow` contains only `material`, `tasks`, and `watchers`; that `tasks` is non-empty; that type names, roles, materials, `outcomes`, `on_result` targets, `claim`, and `max_claims` are valid; that `title` is non-empty and at most 240 characters, and `description` / `guide` are non-empty; that `input` / `output`, when omitted or `null`, mean no contract, and when declared have valid field names, types, `description`, `required`, `items`, `reference_where`, `pin`, `subject`, and JSON Schema constraints; that `pin` and `subject` are used only on `record_ref` fields in `input`, that each type has at most one `subject: true` field, and that it is not combined with a top-level `subject` or `pin: true`; that `on_result` objects contain only `task` and `map`, that every `map` key is declared in the target type's `input`, and that sources reference only declared `input.<field>` / `output.<field>` of the current type or `result` / `reason` / `subject` / `parent`; that no work-item type name collides with an existing `triggers` rule; that `workflow.material` does not collide with an existing material file; that there is at most one `finish` and that it does not appear together with an existing `project.completion`; and that each watcher's `where` fields and `open` type are valid.

## 2. What the compiler produces

`workflow` exists only in the authored source. The loader generates the following in the normalized view (`source_document()` still returns the authored text):

1. **The work-item material** `<material>`: `kind: list`, `initial_status: pending`, `status_values: [pending, cancelled, ...all outcomes]`, plus the original fixed business fields:
   - `kind`: work-item type (required)
   - `subject`: `record_ref`, the record the item is about
   - `subject_revision`: `integer`, the version of that record when the item was created
   - `summary`: `string`, the handoff note or the previous work item's result reason
   - `parent`: `record_ref`, the work item that produced this one
   - `dispatch_mode`: `active_trigger` / `passive_claim`
   - `max_claims`: integer, optional
   Only when a work-item type declares the corresponding contract are optional object fields appended after the fixed fields:
   - `input`: work-item input; generated when any type declares `input`.
   - `output`: work-item output; generated when any type declares `output`.
   - `pins`: framework-written pinned versions for input references; generated when any type declares a `record_ref` with `pin: true` in `input`.
2. **Dispatch trigger rules**: one rule per work-item type, named after the type
   ```yaml
   <task_type>:
     material: <work-item material>
     where: {domain.kind: <task_type>, status: pending}
     roles: {<assignee>: 1}
     result: [<outcomes>...]
   ```
3. **Role grants**: every assignee gets read access to the work-item material (`bound_record`, work-item fields only; `all` instead when the role also handles `passive` items so it can see claimable work) and write access (`bound_record`, `actions: [set_status]`, `statuses` being the union of that role's outcomes). In addition to the fixed fields, read fields include `domain.input`, `domain.output`, and `domain.pins` as actually declared; dispatch-only `domain.dispatch_mode` and `domain.max_claims` remain with the runtime and operator projections and are not auto-granted to assignees. Existing explicit grants are never overwritten.
4. **Completion condition**: the single `finish` result produces
   `project.completion = {material: <work-item material>, where: {domain.kind: <type>, status: <result>}, writer_roles: [<assignee>]}`.
5. **Runtime metadata**: `config.raw["workflow"]` holds the normalized
   `{material, tasks: {<id>: {assignee, subject, outcomes, on_result, claim, max_claims, title?, description?, guide?, input?, output?}}, watchers: {<id>: {material, where, open}}}` for the state layer and Task Center. String `on_result` entries stay strings; object entries normalize to `{task, map}`.

## 3. Runtime semantics

### 3.1 Opening work items

- **Watchers**: when a confirmed state commit moves a shared record from "not matching" to "matching" (a new matching record counts too), a work item of the `open` type is created in the same transaction, with `subject` pointing at that record and `subject_revision` set to its version at that moment; when the type declares its primary target in `input` (`subject: true`), that same record also fills the input field before validation. The dispatch trigger occurrence is registered in the same transaction. Apart from the primary-target input, watcher opening does not fill required input; see 1.3. Updates that keep matching (including `state.update`) never open a second item; leaving the condition and entering it again opens a new one. `state.replace` creates a new record ID and voids the old record; for watchers the successor is treated as a continuation of the same logical record, so no new item is opened when the replaced predecessor also matched the condition.
- **Manual opening**: a role with `append` permission on the work-item material may call
  `task.delegate(rule: <work-item type>, fields: {subject: {material: ..., id: ...}, summary: ..., input: {...}})`; operators may also append records carrying `domain.kind` and `domain.input` directly. `input` is validated against the type's contract; for `pin: true` references the framework records pinned versions in `domain.pins`. The role must keep `task.delegate` in `tools` and be granted `append` (or `replace`) on the work-item material. On creation the framework fills in `domain.kind`, `domain.subject_revision`, `domain.dispatch_mode`, and `domain.max_claims`, and rejects a non-empty `domain.output`.
- **Result routing**: after a work item moves from `pending` to an outcome, if `on_result[outcome]` names another type (a string or `{task, map}`), the next work item is created in the same transaction: it inherits the previous `subject` and pins that record's **current** version, `summary` takes the previous item's `status_note.reason`, and `parent` points at the previous work-item record. When the route carries `map`, the framework resolves each source path against the updated ticket (`domain.input` / `domain.output`, `result`, `reason`, `subject`, `parent`) and writes the result to the next item's `domain.input`; target fields must already be declared in the target type's `input`, and a missing source fails the submission without leaving a partial work item. Fields not listed in `map` are not inherited automatically. `finish` opens nothing; `wait` and unmapped outcomes open nothing automatically.

### 3.2 Dispatch and assignment

Dispatch reuses the existing trigger mechanism: when a work item enters `pending` an occurrence is registered, and an instance bound to that item (version pinned) is created for the `assignee` seat. The instance's initial input contains the work-item record itself plus the `subject` record projection trimmed by the role's read permissions (above 64 KiB only a reference and a read hint are given). Within its read permissions, the assignee can read the work item's `domain.input` and `domain.output`.

The bound execution also receives a sanitized task-contract summary in the trigger message: the current type's `title`, `description`, `output` field summary (name, type, required, description, enum values), and `guide`. The `guide` is operator-authored supplementary guidance; it does not affect eligibility and does not replace program validation. The summary never includes `assignee`, `on_result`, `map`, `dispatch_mode`, `max_claims`, claim, or seat metadata. The section is omitted when none of these are configured.

The permission scope `records: subject` means "the record this execution's bound work item points at through `domain.subject`". An assignee can reach only the record its work item is about, never other records of the same material. The assignee's `tools` must keep `task.reply` (or use `tools: all`); work items with `claim: passive` are taken by claimable instance groups through `task.available` / `task.claim`, which must likewise be enabled explicitly in `tools`.

### 3.3 Delivery, structured output, and version pinning

The assignee submits one of the `outcomes` with `task.reply`, optionally attaching `reason` and structured `output`. On submission:

- Only the execution bound to this work item may submit `output` through `task.reply`; other callers or non-workflow materials are rejected. Multi-person independent results do not support `output`.
- When the work-item type declares an `output` contract, `output` must be an object satisfying required fields, declared fields, types, and constraints. A missing required output, an undeclared field, or an invalid value rejects the whole submission: the work item keeps its status and neither `output` nor the status note is written. Types without an `output` contract reject a non-empty `output`.
- After validation succeeds, the work-item status, `status_note.reason`, `_status_writer`, and `domain.output` are written atomically in one transaction, and the trigger occurrence is closed.
- If the work item has a `subject`: the **current** version of that record must still equal the item's `subject_revision`; if it was rewritten, submission is allowed only when the writer is this very execution (the same instance, meaning the assignee advanced the working draft itself), otherwise a conflict is returned and the item must be resubmitted. This keeps an old review result from landing on a newer draft.
- If the work item's `input` declares a `record_ref` with `pin: true`: the pinned reference must still be active and at the version recorded when the item was created; an external rewrite or invalidation returns a conflict, while an update written by this very execution is still accepted.
- Routing then follows `on_result`: a string target opens the next work item directly, while an object route also applies `map` to build the next item's `domain.input` (see 3.1).

A read-only reviewer has no write access to the `subject`, so the version it sees is pinned; a role that rewrites the working draft may do so repeatedly within the task and hands the latest version to the next work item. In v1, rewrite working drafts with `state.update` (record ID unchanged, version incremented); `state.replace` creates a new record ID and the work item's `subject` binding does not follow the replacement chain.

### 3.4 Completion

Once a `finish` result is committed, the work-item record satisfies the compiled `project.completion` (type, result, and writer role all match), so the project's existing completion check holds.

### 3.5 v1 boundaries

- `input` / `output` field contracts, `pin`, and `on_result.map` are now customizable; the remaining boundaries are one assignee seat per work-item type, at most one `subject` per work item, and no built-in parallel independent reviews (use several work items or native `triggers` plus `join`).
- `on_result.map` accepts only `input.<field>`, `output.<field>`, `result`, `reason`, `subject`, and `parent` sources; target fields must already be declared in the target work item's `input`, and `map` never inherits unlisted fields implicitly.
- Watcher opening fills only a `subject: true` primary-target input field automatically; keep other required input fields optional or open the item manually / with `task.delegate` and supply `input` explicitly.
- `pin: true` is supported only on `record_ref` fields in `input`, not on `output`; multi-person independent results do not support `output`.
- Watchers open items only for condition entries produced by confirmed state commits after the configuration takes effect; they do not backfill historical items for records that already matched. Open those manually as an operator or an authorized role.
- A `wait` or unmapped outcome leaves the work item at that outcome until an operator or coordinator opens a new one.
- Opening an item manually again for the same subject after `finish` does not automatically void the old completed item; handle the old item explicitly or use an existing `project.completion` rule to reopen.
- Rewrite a work item's `subject` with `state.update`; `state.replace` creates a new record ID and the binding does not follow the replacement chain.
- Do not set `loop.max_cycles` on assignee roles (or set it large enough): the same instance keeps cycling through sections with its Flow until `task.reply` submits a result, and trigger resolution closes it. A Flow clears its step sessions after each round, so step 1 of the next round still starts a fresh session. To keep the first two steps read-only, declare read-only `tasks` (`{records: bound_record}`) plus `write: {}` in the step `permissions`; a step layer that declares `permissions` must also cover the work-item material it accesses, or simply omit step-level `permissions` and inherit the role's.
- The Task Center shows the work-item contract and actual handoff data; edit `workflow` through the YAML editor — form-based handoff-card editing is not wired up yet.

## 4. Example

The following is a generic syntax example for `workflow` task contracts (the type names are inherited from the earlier paper-simplification scenario). Both `paper-handoffs` and `paper-simplification` have moved to top-level `tasks:` and no longer contain `workflow` or watchers; the core `research`/`api` examples do not use this block either. This example only illustrates `workflow` `input`/`output`/`pin`/`on_result.map`; see [paper-simplification](../examples/paper-simplification/README.md) and [paper-handoffs](../examples/paper-handoffs/README.md) for the current paper templates.

```yaml
workflow:
  tasks:
    simplify_manuscript:
      title: Simplify manuscript
      description: Simplify the manuscript section by section and state the revised scope, checked steps, and review focus on handoff.
      guide: Prefer substantive simplifications that affect the conclusion; do not drop essential assumptions, quantifiers, or boundary cases just to shorten the text.
      assignee: simplifier
      input:
        manuscript:
          type: record_ref
          required: true
          subject: true
          description: Manuscript under simplification.
        review_focus:
          type: string
          required: false
          description: Revision focus requested by the reviewer; mapped from the previous review's finding on revision.
      output:
        completion_note:
          type: string
          required: true
          description: Scope revised, checked steps and citations, and points the reviewer should focus on; state open issues when blocked.
      outcomes: [submitted, blocked]
      on_result:
        submitted:
          task: review_manuscript
          map:
            editor_note: output.completion_note
        blocked: wait
    review_manuscript:
      title: Independently review manuscript
      description: Independently verify the manuscript's mathematics and citations and submit a traceable review outcome.
      guide: Verify the mathematics and citations independently; the simplifier's handoff note is context, not evidence of correctness.
      assignee: reviewer
      input:
        manuscript:
          type: record_ref
          required: true
          subject: true
          description: Manuscript under review.
        editor_note:
          type: string
          required: true
          description: Handoff note from the simplifier, mapped from the previous work item's output.completion_note.
      output:
        finding:
          type: string
          required: true
          description: Review finding; required for accepted, revise, and author_input.
      outcomes: [accepted, revise, author_input]
      on_result:
        accepted: finish
        revise:
          task: simplify_manuscript
          map:
            review_focus: output.finding
        author_input: wait
  watchers:
    new_manuscript:
      material: manuscript
      where: {status: draft}
      open: simplify_manuscript
```

In this generic example, the manuscript record keeps only research content and editorial status; the simplifier saves its working draft in place with `state.update`. Routing fields such as `stage` are gone, and every transition is recorded on work items. On submission, `output.completion_note` is mapped into the review item's `domain.input.editor_note`; on revision, the review's `output.finding` is mapped into the new simplification item's `domain.input.review_focus`. The Task Center shows both types' `title`, `description`, `input_schema`, `output_schema`, actual `input` / `output`, `routes` (including `map`), and `input_pins`.

Open work that does not need a fixed chain can be written as a task-first pool (`input` / `output` are optional, so fixed-field work items keep working unchanged):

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

- `src/cordate/config/workflow.py`: validation and compilation (`compile_workflow`, `grant_workflow_permissions`) including `title` / `description`, `input` / `output` field contracts, `pin`, and `on_result` objects / `map` validation, plus read-only helpers `task_definition`, `watcher_rules`, and `task_material`.
- `src/cordate/config/loader.py`: parses and compiles `workflow`; `validate_permissions` accepts `records: subject`.
- `src/cordate/state/workflow.py`: state-layer semantics — input validation and `domain.pins` creation on open (`validate_entry`), output validation on conclusion (`validate_output`), result routing and `map` resolution (`_route_value`, `follow_up_tickets`), watcher opening, and version pinning (`check_subject_pin`, `check_pins`, `ticket_entry`, and so on).
- `src/cordate/state/permissions.py`: record-scope checks for `records: subject`, based on the work item bound to the execution.
- `src/cordate/state/api.py`: trigger input carries the `subject` projection; state commits validate and atomically write `domain.output`, invoke watcher opening and result routing (the receipt's `workflow_tickets` lists work items opened in the same transaction); work-item creation fills in `subject_revision`, `dispatch_mode`, and `max_claims` and validates input contracts.
- `src/cordate/state/task_results.py` (and `src/cordate/tools/tasks.py`): version-pinning checks before a result is submitted; `task.reply` passes `output` through to the ticket status submission.
- `src/cordate/task_center.py`: Task Center `workflow` projection, including `title`, `description`, `input_schema`, `output_schema`, actual `input` / `output`, `routes` (with `map`), and `input_pins` (pinned revision, current revision, and stale state).
- `src/cordate/runtime/session_prompt.py`: renders the work item's subject projection into the trigger input.
- `src/cordate/state/session_access.py`: explains the `records: subject` scope in prompts.
