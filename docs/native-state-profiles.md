# 科研案例优先使用原生状态与配置

## 设计边界

科研案例负责表达研究方法：有哪些角色，怎样选问题，如何提出猜想，如何审查，何时重新证明，以及什么证据可以支持完成。事实、笔记、任务、反馈、讨论、引用和研究结果使用框架已有的 graph、list、message board、记录引用及权限。

所有参考案例都以同一规则制作：优先把全部科研状态和工作交接映射到本框架。这些案例均不加载 deployment.extensions。Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、`software_team`、`film_crew`、`public_opinion`、`paper-simplification` 与 `paper-handoffs` 均使用顶层 `tasks:` 编译的共享 `tasks` 材料，任务输入/结果/outcomes 合同由 `tasks` 材料校验；没有材料触发器、系统 `goal` 或 `task_completion`。Danus、Pharos 与 `pharos-simple` 的 facts/glossary 只存正式记录（无 proposal，只有 verifier 可写），Xean 的 `proposals`/`review_feedback` 是普通领域材料；未迁移的核心 `research`/`api` 等模板仍使用 read/write/propose、先审后入的通用提案与材料触发。

本项目的核心是把繁杂科研流程转为简单文件和角色配置。原生数据表达与任务能力已经足够时，不能因上游的类、数据库、消息格式或展示方式而引入脚本。研究者使用本项目自己的网页。未来适配遵守 [profile-adaptation.md](profile-adaptation.md) 和根目录 AGENTS.md。

只有现有配置确实不能执行的真实科研操作才用普通工具，例如外部检索或数值计算。工具不同时接管数据存储、调度、上下文拼装和展示。

## Danus、Pharos 与 pharos-simple 的科研状态

### Danus：任务协作模型

| 科研概念 | 框架原生表达 |
| --- | --- |
| 已审查事实 | `facts` graph，只存已验证记录（`initial_status: verified`，无 proposal）；正文与证明为项目字段 |
| 前提依赖 | 原生图关系、`record_ref` 与 `predecessors` |
| 候选结果 | `tasks` 中的 `review_fact` 任务输入；不写入 facts，不是前提 |
| 独立定义 | `review_definition` 任务；通过后由 verifier 写 accepted glossary |
| 审核报告 | `review_fact` / `review_definition` 任务的阶段结果（`domain.stage_results`），无 review_feedback 材料 |
| 共享记忆 | `global_memory` 普通共享 list，仅作数据和沟通，不触发智能体 |
| 私有草稿 | 实例私有 workspace 文件（`workspace.list/read/write`），非状态材料 |
| 任务协作 | `tasks` 材料 + 顶层 `tasks:` 编译；`research`/`helper`/`review_fact`/`review_definition`/`recheck`，`task.delegate/reply/available/claim` |
| 审核与派发 | verifier 按任务冷启动；facts/glossary 只有 verifier 在 accepted 前用通用 state.append 写入 |
| 撤销与复查 | `recheck` 任务由 verifier 用通用 state.set_status/invalidate 处理，报告与证据在任务记录 |
| 项目完成 | main 写 `project_status` completion，引用 active/verified facts；无系统 goal 阶段 |

Danus worker 先执行绑定任务，任务完成后 `task.reply` 并继续常驻自主循环；`assigned` 的 `research` 任务由运行器绑定给符合条件的常驻 worker，`claimed` 池化任务通过 `task.available`/`task.claim` 领取；无任务时自选方向。完整候选通过 `task.delegate(rule="review_fact")` 提交；不调用 `state.propose`、不写 facts，不做同 ID proposal_revision 重提。main 续接会话并在私有 workspace 内部维护目标/路线，创建/读取平级任务，不创建任务树。verifier 冷启动只读绑定任务与正式 facts/glossary/sources，不读题面/OPERATOR/用户消息/global_memory/其他任务。

### Pharos：任务协作 + 路线/检查点模型

| 科研概念 | 框架原生表达 |
| --- | --- |
| 已审查事实 | `facts` graph，只存 active/verified 正式事实（`initial_status: verified`，无 proposal）；正文、证明、前提和定义均为项目字段 |
| 前提依赖 | 原生图关系、`record_ref` 与 `predecessors`；`graph_links` 从字段派生显示 |
| 候选结果 | `review_fact` 任务输入；未通过前不写 facts、不是前提 |
| 独立定义 | `review_definition` 任务；通过后由 verifier 写 accepted glossary |
| 审核报告 | `review_*` / `recheck` 任务的 `domain.stage_results`，无 review_feedback 材料 |
| 共享记忆 | `global_memory` 普通共享 list |
| 私有草稿 | 实例私有 workspace 文件，非状态材料 |
| 任务协作 | `tasks` 材料 + 顶层 `tasks:`：`research`/`helper`/`review_fact`/`review_definition`/`recheck` |
| 审核隔离与并行 | verifier 按审核任务以 dedicated 实例冷启动；只读绑定任务与正式 facts/glossary/sources/expert_guidance |
| 路线与研究指导 | `route_board`、`checkpoints`、`expert_guidance`、`worker_reports` 等共享 list/message board，按角色权限读写 |
| 辅助研究 | `helper` 任务绑定独立 helper，报告以 `evidence_status=unverified` 保存在任务结果 |
| 有界计算 | worker 的 `custom.polynomial_probe`；实际输入、输出、局限写入 `computations` |
| 项目完成 | main 写 `project_status` completion，引用 active/verified facts；无系统 goal 阶段 |

Pharos worker 通过 `task.delegate(rule="review_fact")` 提交完整候选；verifier 在绑定的独立任务中按顺序审查，只有零 `critical_errors` 且零 `gaps` 时先用通用 `state.append` 写 `facts`，再把事实 `definitions` 登记到 `glossary`，最后 `task.reply(accepted, output=完整报告, evidence_refs=[实际写入记录])`。退回时不写图，作者修订后创建新的完整审核任务；旧任务保留为历史。没有 proposal、proposal_revision、review_feedback 或 state.propose。

候选隔离、任务绑定、输出合同和证据写入由核心保证；符号完整性、零缺口判断、不自审、词表登记和依赖复查是角色责任。main 恢复轮次补查缺失登记，不存在隐藏索引同步器。Danus 与 Pharos 原契约的大部分科学段落已恢复；具体差异和验证见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。

Danus/Pharos/`pharos-simple` 的 verifier 均绑定共同 `reviewer_models`，在启动审核前检查所选模型、执行来源和所需能力，取得共同执行授权才开始。本地实例设置不能放宽共同名单；这不是等审查输出产生后才检查。详见 [执行准入](execution-admission.md)。

`pharos-simple` 在上述模型上增加 `conjectures` 留言板，保留 10 个角色，并把原 `conjecture_tasks` 合并为 `conjecture_propose`/`conjecture_check`/`conjecture_refute`/`conjecture_prove`/`conjecture_subordinate`/`conjecture_review` 六类 dedicated 任务。数值与猜想岗位通过绑定 `task.reply` 交回主题、回复、摘要和计算；`conjecture_prove`/`conjecture_refute` 在达到严格标准时创建带 `conjecture` 与 `verdict` 的 `review_fact` 任务。verifier 通过后先写事实、再回帖核验过程、最后用 `state.set_status` 把首帖设为 `已证明`/`已否定`，证据须同时含同主题回复与匹配的已核验事实。

事实撤销使用原生状态作废和依赖查询。依赖引用数组是完整声明，graph_links 在网页从 predecessors 派生显示关系；state.query relation 仍只查实际 edge，引用字段查询用于完整依赖；审核者同时查询关系与引用数组，检查受影响后继并安排重新审查；当前配置没有自动级联撤销程序，不能把这项旧实现能力描述为已自动保留。依赖有效性是科研审查规则的一部分。

可选外部定理检索仍是科研工具，脚本放在配置的 `tools/scripts/`。普通事实和记忆管理不依赖它。

## Xean 的原生材料与科研角色

Xean 保留探索、协调、来源检查、正确性检查、完成条件检查，以及“提取命题 → 盲证明 → 重构比较”的研究方法。当前由顶层 `tasks:` 编译的共享 `tasks` 承担全部任务协作，共 11 个材料：`tasks`、`notes`、`facts`、`proposals`、`checks`、`proofs`、`filings`、`review_feedback`、`campaign`、`search_runs`、`user_messages`。原 `goal`、`exploration_tasks`、`proof_tasks`、`review_tasks` 已删除；`proposals` 与 `review_feedback` 保留为普通领域材料，不启用 proposal 审批工作流。四类检查由相应角色完成，同一审查尝试的检查和依赖由协调者依据明确规则综合。

| 内容 | 原生材料和角色 |
| --- | --- |
| 研究笔记及依赖 | notes graph |
| 候选与审查尝试 | `proposals` 普通 list；`review_feedback` 普通 message_board，反馈主题按 `proposal_ref` 归组 |
| 任务与检查 | `tasks` 的 5 类任务：`exploration`（explorer）、`review_source`（source）、`review_correctness`（correctness）、`review_requirements`（requirements）、`blind_review`（statement）；全部 dedicated、P2、由 coordinator 创建 |
| 来源、正确性、完成条件、重构结论 | `checks` list，记录绑定任务引用与可信作者 |
| 盲证任务与隔离 | 同一 `blind_review` 任务的 `statement → proof → reconstruction` 三阶段；`statement` 结果 `targets`/`premises`，`proof` 结果 `joint_proof`/`proof_ref`，`reconstruction` 完成本任务 |
| 独立构造的证明 | `proofs` list，由 `proof` 角色写入并通过阶段结果引用 |
| 接受的成果与项目完成 | `facts` graph、`checks`/`campaign` 证据和 `search_runs.finished`；`campaign.accepted` 或已完成的 `exploration` 任务作为完成证据 |

`blind_review` 的 `statement` 阶段 outcome `ready` 进入 `proof`，`proof` 阶段 outcome `proved` 进入 `reconstruction`，最后由 `reconstruction` 提交 `done` 完成整个任务。`proof` 角色只读到冻结的 `problem`、`completion_criteria` 与 `domain.stage_results`（含 `statement` 阶段的 `targets`/`premises`）；`notes`、`checks`、`proposals`、`filings`、`user_messages` 和原证明/报告都不在其读取权限内。普通 `state.get/query` 也不能绕过这层字段投影。没有额外的 `read_notes` 或 `submit_*` 数据接口；阶段推进统一通过 `task.reply`。

命题提取不忠实时，coordinator 为同一候选创建新的 `blind_review` 任务，并在 `instruction` 中引用纠正记录；旧 READY、旧证明或旧比较不能算作新批次的通过。失效事实由 explorer 追加普通作废请求（`proposals` 普通记录，`target_ref` 指向事实）；coordinator 按独立证据核对后调用普通 `state.invalidate`，用 `reason`/`evidence_refs` 关联候选、报告与实际目标。禁止自审属于协调角色的科学规则。

原来由 Python 接受器逐项计算的科学条件，现在由 coordinator 的提示词明确规定并执行。框架硬性检查身份、权限、任务绑定、有效状态引用以及必需结案字段；它不保证模型对“四项检查是否充分、论证是否正确”的判断永远正确。此版本保留科研方法，不宣称逐指令复现原调度器和确定性策略函数。

Xean 的 8 个角色为 `coordinator`、`explorer`、`source`、`correctness`、`requirements`、`statement`、`proof`、`reconstruction`；全部默认主节点运行。coordinator 与检查/盲证角色绑定共同模型政策，同样遵循执行前准入。它们的科学判断依据与状态权限各自保持明确，不由型号标签替代独立检查。

## 任务模板与旧模板的绑定记录权限

未迁移的核心模板仍把触发规则集中在 agents.yaml 的 `triggers`，使用 material、where、roles 三项表达来源、条件和全网数量；角色保留科研职责、权限、执行与 `task_completion`，本机用实例组 `max_concurrent` 提供承接容量（详见 [triggers.md](triggers.md)）。已迁移任务模板不使用材料触发，而由顶层 `tasks:` 编译共享 `tasks` 材料、任务绑定、输入/结果/outcomes 合同、阶段结果与派发策略（详见 [task-center.md](task-center.md)）。

任务模板的协作角色对 `tasks` 使用 `records: bound_record` 读取当前绑定任务，并用 `task.reply` 提交阶段结果；普通 `state.*` 对任务材料的生命周期写入会被拒绝。协调者则通过 `task.delegate`、`task.set_priority`、`task.resume`、`task.cancel` 管理未终态任务。下面示例说明绑定记录范围；具体材料名按角色配置：

```yaml
permissions:
  read:
    tasks:
      records: bound_record
  write:
    tasks:
      records: bound_record
      actions: [set_status]
```

`bound_record` 从共享的可信执行准入记录中取得 `task_ref`。必须匹配当前 node、role、instance、execution，并且执行尚未结束；模型不能通过工具参数另选绑定。任务模板用它让发言者、检查者或盲证角色只读取当前绑定任务及其获准字段；旧模板的触发器也用它把审核者、helper 等限制在本次来源记录。字段投影继续与材料、记录范围取交集，因此 STORM 的 `input_refs`、Virtual Lab 的 `meeting_ref`/`context_refs`、SciAgents 的 `input_refs`/`path_ref` 和 Xean `proof` 阶段的笔记/摘要/支持闭包/candidate 都不会进入模型可见输入。

旧模板的触发初始输入也使用有效读取权限投影，只包含这条来源记录。对来源材料的可信绑定继续约束工具查询，不能通过另一记录 ID 扩大范围；额外事实、文献或结果材料按角色权限开放。来源退出最初匹配条件不自动停止所有处理者，结束仍由配置的 `task_completion` 或轮次控制决定；任务模板的结束则由任务状态、阶段结果和完成信号决定。

公开的只读 author 另包含可信 role_id 和 node_id，供协调者核验检查究竟由哪个角色产生；这些信息来自 Principal，模型不能自填或修改，也不扩大权限。旧记录缺失角色时不能猜测补齐。

角色、实例和字段范围仍取交集。某实例添加 `records: all` 不能扩大角色已有的 `bound_record` 范围。没有有效准入或已确认结束的执行没有这种访问权限。

## Aletheia

Aletheia 已迁移到任务协作模型，最终保留 6 个材料：`tasks`、`problems`、`candidates`、`reviews`、`solutions`、`unresolved`；原 `goal`、`work` 和材料触发器已删除。`tasks:` 定义 `generate`（generator）、`revise`（reviser）、`verify`（verifier）三类 dedicated/P2 任务，由 coordinator 创建。

生成者与修订者把新版本写入 `candidates`（`work_ref` 指向创建它的 `tasks` 记录），再通过 `task.reply` 提交必填的 `candidate_ref`；验证者在独立任务中读取绑定任务的题面与候选正文，保存 `reviews`、用 `state.set_status` 把候选定为 `correct`/`minor_fixes`/`critically_flawed`，再 `task.reply` 提交必填的 `review_ref`。验证者对 `candidates` 的读取是字段投影：`records: all` 但只投影候选元数据，待审正文来自绑定任务输入，不是 ACL 级只绑单个 candidate。结项由 coordinator 将 `problems` 置为 `finished`（`record_state: active`），并附 `solutions` 或 `unresolved` 证据。[案例配置](../examples/aletheia/README.md)

## Virtual Lab、STORM 与 SciAgents

| 案例 | 当前任务模型与原生状态 | 保留普通工具 |
| --- | --- | --- |
| Virtual Lab | `tasks` 4 类发言任务（`principal_investigator_turn`、`scientific_critic_turn`、`statistician_turn`、`signal_scientist_turn`，均 dedicated/P2）；结果必填指向 active `turns` 的 `turn`，`done` 要求证据；`lab_status`（`domain.outcome: completed`）结项。原 `goal`、`turn_tasks` 与触发器已删除 | 可选 PubMed Central（PMC）HTTP |
| STORM | `tasks` 11 类任务（`related_topics` 至 `polisher`，均 dedicated/P2）；结果必填 `summary`、可选 `result_refs`，`done` 要求实际写入证据，`blocked` 要求理由；`campaign`（`status: completed`）结项。原 `goal`、`work_items` 与触发器已删除 | 可选 SearXNG HTTP |
| SciAgents | `tasks` 6 类任务（`ontologist`、`scientist`、`expander`、`critic`、`modeling`、`experimental`，均 dedicated/P2）；结果必填 `output_ref`，`done` 要求证据；`campaign`（`domain.outcome: protocol_complete`）结项。原 `goal`、`work_items` 与触发器已删除 | 无 |

这三个案例使用普通模型协调角色发布原生任务，并由 coordinator 以 `task.delegate` 创建、必要时 `task.resume`/`task.cancel`。没有 Python 状态控制器、独立来源索引、原消息构造器或 UI 数据模型。运行器负责真实执行事实，科研角色通过 `state.*` 显式保存输出，再用 `task.reply` 提交任务结果。

Virtual Lab 与 SciAgents 的阶段角色只读取绑定任务中的必要输入和自身输出。Virtual Lab 的任务字段投影隐藏 `meeting_ref`/`context_refs`，STORM 隐藏 `input_refs`，SciAgents 隐藏 `input_refs`/`path_ref`；这些引用仅协调者可见。STORM 完整来源库由 coordinator 选材，科学角色只见本次 `evidence_text` 与来源元数据；前序研究结果按任务选入输入；角色不能因为知道一个别人的结果 ID 就读到正文。上下文文字是否忠实来自协调角色的科学责任，记录/字段越权由框架拒绝。

STORM 的 [1] 等编号只是稿件显示，真实出处是原生来源引用；模型须核验语句是否被材料支持。SciAgents 图关系使用原生 graph，固定七字段由 YAML 检查；选择研究路径不再冒称执行旧 BFS。原界面的状态展示、文章阅读或图布局不移植。

模型协调与重试可能增加调用。Virtual Lab 默认十四发言、SciAgents 十二阶段仅说明科学步骤，不是总模型调用数量。原始方法与提示词保留，当前调度与消息顺序不宣称和上游程序逐指令等价。

两个论文模板同样使用 `tasks`：`paper-simplification` 以单个 `paper_simplification` 任务的 `simplify`/`review` 两阶段推进，`paper-handoffs` 以 `simplify_manuscript` 与 `review_manuscript` 两个任务类型交接并用 `pin: true` 钉住稿件版本。两者都只有 `tasks` 与 `manuscript` 两个材料，审核员只能读取 `domain.text` 与稿件元数据。[paper-simplification README](../examples/paper-simplification/README.md) · [paper-handoffs README](../examples/paper-handoffs/README.md)

## 原始材料和已有项目

上游原提示词、源码、技能、许可和来源清单继续保留。所有这些案例的运行提示词明确适配为原生状态操作，避免要求模型调用已删除的上游 CLI 或工具。原文归档不作为可执行组件自动加载。

新模板通过原有 `init --template` 创建。旧版项目目录不会自动变为新 schema；需要切换时，应按新模板建立项目并明确导入需要保留的科研记录。框架不会替用户把旧状态的 ID、权限和审核证据悄悄改写成另一套结构。

实际配置、权限闭环和验证结果见各案例 README 与 [验证报告](verification.md)。

## 科研信息的版本和失效

公共词表不只停留在静态资产；独立 glossary 保存项目定义版本。独立 sources 承载出处和 corrects 勘误，facts 用引用连接，纯书目修改不改变事实身份。global_memory 判断状态与 facts 的数学状态区分。Danus、Pharos 与 `pharos-simple` 的失效前提都通过 `recheck` 任务交接，verifier 用通用 state 工具实际处置并在任务结果报告；不再有 `recheck_tasks`/`recheck_reports`。当前直接引用条件及准确保证见 [research-state-repairs.md](research-state-repairs.md)。


二次原项目核对还保留了 Xean 的探索—协调—核验交替、默认 10 个科学轮次、协调者提名与外部核验凭据（现由 `exploration`、`review_*` 任务与 `search_runs` 承载）；检查角色只读绑定任务包及引用元数据。STORM 的原默认参数、无视角分支、通过执行端真读相关目录、每阶段输入以及导语/去重相同输入通过 `tasks` 的 11 类任务与提示词对齐。Danus/Pharos 主控续接会话，其它角色冷启动，主控偏好不注入科研判断；论文正文读取复用执行端原生能力。所有已迁移模板均使用任务协作模型（见各模板 README），不再使用材料触发器；Danus/Pharos/`pharos-simple` 另有 facts/glossary 的 proposal 移除。详情见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。
