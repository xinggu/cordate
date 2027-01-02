# 状态权限：阅读、写入与提案

在工作台打开「材料权限」，选择角色，每种状态材料显示「读」「写」，声明 proposal 的材料另有「提案」列。登录管理后可勾选并保存。网络项目由发布节点发布共同角色权限，其他节点确认后生效。私有材料仍只属于创建它的实例。

新角色的 YAML 可直接按材料填写，例如：

```yaml
permissions:
  facts: {read: true}
  notes: {read: true, write: true}
  inbox: {write: true}
```

省略的开关默认为关闭。新建角色授予读可查询、获取和导出材料；授予写可执行材料支持的写操作，仍检查 schema、状态转换、任务绑定及工具权限。角色中的 `permission_limits` 是模板自带的限制，供隔离审核和旧项目兼容使用，一般设置权限时无需编辑。切换旧角色的开关会保留原有记录、字段、导出和动作范围，再次开启时恢复原范围。下层可以用同一开关格式收窄角色授权。

下文说明已有细粒度配置和模板约束的执行语义。

当前框架的材料权限为 `read`、`write`、`propose`。propose 只对声明了 proposal 工作流的材料有效；它保存候选，不授予正式写入或自审权。审核报告、会议和科研请求仍使用普通材料。已迁移到顶层 `tasks:` 的模板不使用 `propose` 或材料内审批：候选与阶段产物放在任务输入/阶段结果中，正式结果由具备写权限的角色通过普通 `state.*` 写入，再用 `task.reply` 提交任务结论；未迁移的核心 `research`/`api` 等示例仍保留原生提案与 flow 用法。

工具及请求字段见 [state-api.md](state-api.md)。模型与执行来源的资格在启动前处理，见 [execution-admission.md](execution-admission.md)。科研完成后的检查不代替执行准入。

会话首条消息按本次身份、节点政策、步骤选材与工具名单列示可操作材料。共享范围和获取、提交、提案的字段范围分别呈现。目录名称和字段说明本身不授予操作权限。[历史审核消息样例](pharos-verifier-session.md)

## 1. 权限对应实际材料操作

| 权限 | 能力 | 可配置范围 |
| --- | --- | --- |
| `read` | 描述、读取、查询材料；显式允许时导出 | 材料、记录、字段、导出 |
| `propose` | 提交候选、原作者修订并重提 | 材料、记录、字段 |
| `write` | 新增、改变状态、替换或作废记录 | 材料、动作、记录、字段、可写的目标状态 |
| `propose` | 新建或修订本人待审候选 | 材料、记录、字段；不含正式写动作 |

写入不自动授予阅读，读取也不授予写入。状态写入成功不会扩展当前轮次的阅读范围。

`write.actions` 支持 `append`、`set_status`、`replace`、`invalidate`。普通列表可单独授予 `update` 以保存同一条记录的指定业务字段；旧的写入开关不会自动授予这一动作。`replace` 是“原记录作废并新建替代记录”的原子动作，不要求同时授予一般 `append`；新记录仍须符合材料 schema、初始状态和引用要求。

普通材料的 `write.statuses` 可限定该角色能够写入的结果，例如审核员只可给出通过或退修。当前状态不会限制这次选择。原生提案及项目目标阶段继续使用其专用转换规则。

## 2. 各层权限取交集

`characters/*.yaml` 给出角色授权上限。实例组、受保护的实例设置和 flow 步骤可使用相同结构进一步收窄。

| 配置形式 | 含义 |
| --- | --- |
| 角色没有配置权限 | 没有材料访问能力 |
| 下层省略整个 `permissions` | 继承上层有效范围 |
| 下层显式声明 `permissions` 对象 | 完整的限制集合；未列出的权限类别或材料拒绝 |
| `permissions: {}` | 全部状态权限收窄为空 |
| 已列项省略 `fields` | 没有额外字段限制，仍受上层限制 |
| `fields: []` | 不开放字段 |
| 已列项省略 `records` | 当前材料授权内的全部记录，仍受其它层、触发来源绑定和私有归属限制 |
| `write.actions: []` | 不允许任何写动作 |

下层不能增加角色未授予的类别、材料或动作。字段、记录和可写状态的限制同时满足，不通过任意 YAML 深合并扩大权限。

`tools` 决定实例能直接调用哪些工具，不代替状态授权。配置内 Python 工具使用受限 `context.state` 时仍执行同一权限检查，不能通过包装函数获得额外权限。

## 3. 记录范围

| `records` | 判断依据 |
| --- | --- |
| `all` | 当前材料内符合其它限制的记录 |
| `own_authored` | 记录最初的可信 `author` 属于当前调用身份 |
| `bound_record` | 当前已确认执行授权绑定的那一条任务或事件来源记录 |
| `own_or_bound` | `own_authored` 或 `bound_record` 任一成立；用于既能创建任务又需读取本人审核结果的角色 |

作者由框架从可信身份产生，工具参数不能填写或覆盖作者。`bound_record` 来自运行器和共享准入记录；模型不能传另一个记录 ID 修改绑定。没有有效绑定、身份不匹配或执行已经结束时，不取得该范围。

顶层 `tasks` 编译出的任务材料只允许通过 `task.*` 命令和 `task.reply` 进行生命周期写入；普通 `state.append/update/set_status/replace/invalidate` 在任务材料上一律拒绝。任务创建使用 `append` 权限并受任务类型 `create_roles` 约束；承办者通过 `bound_record` + `set_status` 提交阶段结果；调整优先级、恢复或取消需要显式 `write.update` 授权（通常仅协调者或操作员）；通用 `state.*` 写入业务材料仍按角色权限校验，任务系统不自动授予业务材料写权限。`tasks` 类型/阶段声明为 assignee 的角色与 `create_roles` 会自动获得任务材料的最小读写授权（若角色未显式声明），不会覆盖显式配置。

未迁移模板的触发实例对来源材料另有可信的单记录边界，即使角色的上限是 `records: all`，也不能读取或修改来源材料中的其它已有记录。审核材料内提案时，允许按原有读权限读取同材料的正式前提，其他候选仍受绑定边界约束。已迁移任务模板中，协作角色对 `tasks` 的 `bound_record` 只开放当前绑定任务及其字段投影，`task.reply` 负责提交阶段结果；协调者通过 `task.delegate` 创建任务。其它材料继续使用角色及下层权限。初始任务输入使用同一读取投影，字段不足时不会绕过 ACL 补齐；后续 flow 步骤若明确排除来源则仅保留触发引用，不回填隐藏正文。来源绑定及数量见 [triggers.md](triggers.md)，任务合同见 [task-center.md](task-center.md)。

字段限制作用于读取、查询和导出。结构化引用不授予目标材料读取权，读取目标时仍独立检查。`selected_material_only` 进一步限制本轮可读取的记录与字段，写权限单独检查。

## 4. 项目共享、节点私有与实例私有

省略 `scope` 表示 `shared`，即多个实例可以共用的材料，包括只向某个角色开放的材料。角色授权与材料的存储范围分别生效。

`scope: node_private` 在每个节点的本地状态库建立独立分区。节点上的智能体按角色、实例组和步骤的有效读写权限访问同一份数据。其他节点的同名材料有自己的记录。本节点的网页操作员也不能通过共享材料 API 读取正文。本机文件夹和其他类型的本机文件材料只通过本机直连且已认证的「文件材料」页管理。共享记录不能引用节点私有记录；节点私有记录可以引用项目共享材料或本节点同范围材料。实例私有记录可以引用本节点有权读取的节点私有记录。网络检查点、共享操作回执、自动触发、课题材料和整套进展交接只收录项目共享数据。运行机器的系统账户仍能够直接读取其本地文件。

`scope: instance_private` 为每个实例建立独立本地分区。角色通过普通 `read`、`write` 声明对该材料的授权，系统据此识别并创建所需私有分区，无需另一份私有材料清单。角色相同且配置 `records: all`，也不能跨实例读取私有分区。

实例私有运行数据不进入共享检查点，不支持跨节点迁移，也不承诺关闭后的永久保留。共享记录不能以有效的结构化状态引用指向实例私有记录；需要共享的内容由角色另行写成共享记录。

常驻实例还有本机文件目录 `research-state/<方案标识>/instance-files/<实例ID>/`。运行器按可读范围分子目录，使用 `workspace.list`、`workspace.read` 和 `workspace.write` 列举、读取和原子保存 UTF-8 草稿，也可用 base64 传递二进制材料。工具路径相对于当前可读范围，可带子目录。新轮、新会话和恢复同一实例使用原资料；新实例另建目录。关闭实例会保留这些文件。显式工具名单继续生效，隔离选材步骤不提供私有文件工具。文件不进入共享同步、方案 ZIP 或进展交接。

角色的 `execution.environment: host` 是上述隔离模型的显式例外。它允许运行端使用原生 shell、文件和网络工具，直接以节点进程账户访问本机资源，因此不受 workspace 目录、材料读取范围或共享同步边界约束。该模式需要本机 `deployment.allow_host_environment: true` 且执行端声明 `host_environment` 能力；正式状态写入仍应通过 `state.*` 工具，以便保留任务、预算和同步记录。

Host 共享工作目录（`deployment.shared_folders` 与实例组 `shared_folders`）也是该例外下的协作约定：框架只向获准实例组注入路径与 `CORDATE_SHARED_*` 环境变量，不把它变成操作系统沙箱；需要真实文件隔离时应使用独立 OS 用户、容器或挂载权限。它们与状态材料权限、`shared_files` 附件同步相互独立。

正式成员节点保存完整共享状态，节点管理员可查看自己的 SQLite。节点 token 的角色名单限制执行准入，每份材料的读、写、提案分别与角色、实例组和步骤权限取交集。未列出的角色、材料与动作默认不授予。网页及材料 API 同样受节点的逐材料读写上限约束。共享提交由仲裁节点再次检查，节点私有和实例私有写入在所属节点检查。跨智能体配置导出进展时只包含来源节点可读的共享材料。详见 [网络协议](network.md)。

## 5. 原生提案、普通科研请求与任务协作

尚未迁移到任务系统的核心 `research`/`api` 等模板和自定义配置仍可使用材料内提案：研究者对目标材料有 `{read: true, propose: true}`，审核者有 `{read: true, write: true}`。`state.propose` 按目标 schema 保存 `record_state=proposal`、`pending` 的候选；只在显式查询 `proposal` 时列出。提交者只见本人候选；受触发绑定的审核者只见当前候选，但可以读取同材料中的正式前提。审核者以 `set_status` 到材料 `initial_status` 原子晋升同 ID 和未改写正文，或退回 `rejected`/`needs_revision`。作者修订需当前 `proposal_revision`；旧触发版本不能批准新稿。

### 已迁移模板的任务协作

所有已迁移模板都使用顶层 `tasks:` 生成的共享 `tasks` 材料：角色对 `tasks` 的写入由 `task.reply` 提交阶段结果，普通 `state.*` 不能绕过阶段/证据校验；协调者用 `task.delegate`、`task.set_priority`、`task.resume`、`task.cancel` 管理任务。任务 `input`/`result`/`outcomes` 合同由 `tasks` 材料校验，项目完成由 `project.completion` 的 `where` 条件判定，没有系统 `goal` 阶段、材料触发器和 `task_completion`。其中：

- **Danus、Pharos 与 `pharos-simple`**：不使用 `state.propose`，facts 只存已验证事实、glossary 只存 accepted 定义。worker/main/helper 只读；只有 verifier 在 `review_fact`/`review_definition` 任务审核通过后，用通用 `state.append` 写入并附证据到 `task.reply`。候选位于任务输入，审核报告位于任务阶段结果；无 proposal/pending 候选、无 `review_feedback` 材料、无 `goal` 阶段。`pharos-simple` 的猜想裁决由 verifier 通过普通 `state.set_status` 更新 `conjectures`，并要求同主题回复与匹配的已核验事实作为证据。
- **Xean**：5 类 dedicated 任务全部由 coordinator 创建；协作角色以 `bound_record` 读取绑定任务并用 `task.reply` 提交。explorer 写 `notes`/普通 `proposals`，检查角色写自己署名的 `checks`；`blind_review` 的 `proof` 阶段字段投影只保留 `problem`、`completion_criteria`、`domain.stage_results`，隐藏 `note_text`、摘要、支持闭包、`candidate_ref` 与其它报告。`proposals` 与 `review_feedback` 只是普通领域材料，不启用 proposal 审批。
- **Virtual Lab、STORM、SciAgents**：协调者创建 `dedicated` 任务；科学家以 `bound_record` 读取绑定任务并隐藏协调者专用引用（Virtual Lab 的 `meeting_ref`/`context_refs`，STORM 的 `input_refs`，SciAgents 的 `input_refs`/`path_ref`），只写各自领域材料和通过 `task.reply` 提交结果引用。STORM 的 `done` 要求实际写入证据、`blocked` 要求理由；SciAgents 要求必填 `output_ref`。
- **Aletheia**：`generate`/`revise` 提交 `candidate_ref`，`verify` 提交 `review_ref`；verifier 对 `candidates` 拥有 `records: all` 但只有 `id`/`record_type`/`record_state`/`status` 字段投影，题面与待审正文来自绑定的 `verify` 任务输入——这不是 ACL 级只绑单个 candidate。候选判决由 verifier 用 `state.set_status` 写入 `correct`/`minor_fixes`/`critically_flawed`，并附理由与审查记录。
- **三套团队模板**：`lead` 用 `task.delegate` 派工，执行角色对绑定任务有 `bound_record` 读写与 `task.reply`；任务 `domain.topic` 绑定讨论板主题，`reply_assigned` 只允许在该主题回帖。交付由 `delivery` 的 `status: accepted` 记录结项，`lead` 是唯一 writer。
- **两个论文模板**：`coordinator` 对 `manuscript` 仅有元数据读取权（`id`/`record_state`/`status`/`created_at`/`updated_at`）；`simplifier` 可 `state.update` 稿件，`paper-simplification` 的简化员还可用 `state.replace` 生成新清稿；`reviewer` 对 `manuscript` 是 `records: all` 加字段裁剪，只投影状态与 `domain.text`，不能读取 `brief`/`notes`，也没有稿件写权。项目完成由 `tasks` 的 `domain.kind`、`domain.outcome: accepted`、`status: completed`、`record_state: active` 条件判定，`reviewer` 为最后写入角色。

已有目标的修改请求或多阶段科研审查可继续用普通列表。下面是 `examples/research` 的业务请求示例，不能据此把原生 proposal 改回包装列表。

研究者可以拥有下列权限：

```yaml
permissions:
  read:
    facts:
      records: all
    proposals:
      records: own_authored
  write:
    proposals:
      actions: [append, set_status]
      records: own_authored
      statuses: [withdrawn]
```

`proposals` 只是材料 ID，也可以叫 `candidates`。材料配置初始状态为 `pending`；研究者可以提交候选，但不能把候选标为通过。

审核者配置读取绑定候选、读取事实，并对事实拥有必要的写动作，对绑定候选拥有 `set_status`。它按提示词处理：

1. 读取候选及必要依据。
2. 通过时新增事实，使用材料声明的 `domain.proposal_ref` 保存候选引用。
3. 将候选设为 `accepted`，用通用 `reason` 和 `evidence_refs` 记录理由及成果。
4. 驳回或修订时保存意见，并更新候选状态。

候选和意见保留为科研材料。研究者从本人候选的 `status_note` 取得理由和意见引用。意见另放共享列表时，该列表的读取范围由项目明确配置；框架不自动沿业务字段推导“原提交者”。完整示例见 [examples/research](../examples/research)。

## 6. 通用约束与科研判断

材料可以声明初始状态、合法状态值、转换和结案的必要说明：

```yaml
status_requirements:
  accepted:
    reason: true
    evidence_refs: true
  rejected:
    reason: true
    evidence_refs: true
```

程序检查所需字段和引用是否存在、引用是否获准读取。它不解释 `accepted` 的科学含义，也不自动证明证据属于当前候选或足以支持结论。

| 框架强制 | 项目角色规则负责 |
| --- | --- |
| 作者身份、材料写动作与记录范围 | 独立审查、不自审的科研安排 |
| 字段类型、必填项、初始状态与转换 | 候选是否完整、证明是否正确 |
| 引用存在、读取权限、共享/私有边界 | 来源是否支持结论、结果是否对应候选 |
| 同一个 operation ID 不重复应用 | 新的一次科研意图是否与旧成果重复 |
| 单记录修改的 revision 前置条件 | 多次独立工具调用之间的业务处理顺序 |

正式正式研究正文不原地覆盖，这是状态层固定规则。正式记录修订使用新记录或显式 `replace`，后者保留旧记录和替代关系。尚未晋升的提案可由原提交者用 state.propose 修订同 ID，需提供当前 proposal_revision；旧版本由通用修订历史保留。替换和作废仍须拥有对应的 `write.actions`，不再为这些固定行为增加材料开关。

提示词可以要求审核者先查询已有成果，再补齐未完成的状态登记。这是角色规则，不是跨材料唯一性或一次性业务效果的程序保证。框架没有专门的审批账本，也没有自动的跨材料审核事务。

## 7. 删除的接口与范围

现行 state.propose 与 permissions.propose 是目标材料的通用能力。旧 proposal_collection/review_policy/finalization、专用提案收件箱/反馈用途、效果登记与旧结案参数不因此恢复；旧配置和调用仍应报错。

旧项目须明确调整材料、角色、提示词和数据后使用现行接口；本版本不自动改写原数据库。上游原始提示词和源码可以作为出处归档，但不会因此恢复已删除的框架接口。

绑定范围统一使用 `bound_record`，旧名 `bound_task` 不作为别名保留。角色中的 `activation` 已删除：未迁移模板由共同触发规则及 `task_completion` 取代，已迁移任务模板由 `tasks` 合同与 `task.reply` 阶段推进取代。详见 [triggers.md](triggers.md) 与 [task-center.md](task-center.md)。

## 科研材料修订的授权边界

Danus、Pharos 与 `pharos-simple` 的 glossary 正式写入都由受模型准入约束的 verifier 承担；来源登记与书目勘误由获准角色向 sources 追加，不能重写旧出处。worker 对 global_memory 的状态更新限本人记录，main 可以整理共享判断。这三个事实图模板通过 `recheck` 任务绑定 verifier，并由 verifier 用通用 `state.set_status`/`invalidate`/`replace` 实际修改事实；当前参考模板中已无 `recheck_tasks`/`recheck_reports` 材料。verifier 对 facts 的阅读范围没有因此缩窄为单个事实；Aletheia verifier 对 `candidates` 同样不是 ACL 单条绑定，而是元数据字段投影。引用条件只能收窄写入，不能赋予隐藏字段读取权。

## 留言板权限

在「智能体配置库 → 创建智能体配置」选择角色。在「写入材料」中打开留言板旁的「⋯」，也可从该材料的「角色权限 → 板内权限」进入。勾选发起主题、更正或撤回自己的帖子、管理主题，并选择回帖范围。阅读与导出沿用「读取材料」中的设置。保存后的方案可在创建项目时采用。已有联网项目的共同配置由发布节点更新；各节点需使用支持这些动作的版本。

| 配置项 | 角色可以执行的操作 |
| --- | --- |
| `read.discussion` | 按授予的记录和字段范围阅读。导出另需 `allow_export`。 |
| `start_topic` | 新建主题首帖。 |
| `reply` | 回复任何获准读取且开放的主题。 |
| `reply_assigned` | 回复本次执行实际绑定的任务所指定的主题。没有相应任务的常驻实例没有这种回帖资格。 |
| `edit_own` | 更正自己的开放帖子或撤回自己的帖子。作者以节点及用户或实例身份核对。 |
| `manage_topics` | 重命名、关闭、重新开放或归档主题，也可隐藏帖子。 |

主题工作流可把 `set_status` 授予审核员。科研状态更新须作用于首帖，符合可写目标状态和证据要求；管理讨论的关闭、归档由 `manage_topics` 控制。

例如，一个负责调查的角色使用以下授权。角色工具名单包含 `state.append` 用于发帖，`state.board` 用于更正或撤回。节点 Token、角色、实例组、流程步骤及原有字段权限继续共同约束操作。

```yaml
permissions:
  read:
    discussion: {}
    tasks: {records: bound_record}
  write:
    discussion: {actions: [reply_assigned, edit_own]}
```

三套团队模板的任务均可填写 `domain.topic`，其值为对应 `discussion` 留言板的首帖引用。项目页打开主题，点「派发任务」即可直接关联。负责人也可用 `task.delegate` 登记任务。新任务必须显式指定 `topic` 才能授予回帖资格；`inputs` 中的资料引用不会额外授权。参与者受 `reply_assigned` 约束，只能在绑定任务指定的主题回帖，可用 `reply_to` 回复同主题任意一层。主题关闭或归档后保持可读，重新开放后继续使用原来的引用。Virtual Lab、STORM、SciAgents、Aletheia 与两个论文模板没有留言板；Xean 的 `review_feedback` 是围绕普通 `proposals` 记录的留言板，不是任务讨论或 proposal 审批流。

旧配置的 `append` 继续包含开题与回帖，原有替换、作废和可写目标状态按角色授权处理。为某个角色启用新的细分授权时，编辑器将开题和回帖分别保存，通用替换、作废由明确的板内权限取代。管理过的帖子使用 `state.board`，保留原始编号、作者、处理理由和可追溯版本。隐藏或撤回后的普通读取和新导出只显示占位，后台已确认的历史及此前已取得的副本继续留存。正式联网节点仍是受信的共享状态副本。

舆情模板的智能体中，只有主持人能写入 research_posts。调查员和编辑沿用任务限定的回帖权限；主持人确认一批五条发言时，系统检查每条为可读、有效的段落初稿或补证，并拒绝重复引用。引用必须是同一主题内三个调查岗位的发言。主持人负责按顺序取下一批并核实是否已主持过。
