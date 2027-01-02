# 默认科研方案：上游行为核对与任务/提案适配

本次对照对象是别人的原始智能体项目及其固定版本，不是本框架旧版配置。遵循用户要求：尽量保留原提示词，以原生状态、角色、权限和任务实现科研流程，采用简单方案。没有修改状态存储或移植上游科研控制器。

> 当前变更：**Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、`software_team`、`film_crew`、`public_opinion`、`paper-simplification` 与 `paper-handoffs` 均已迁移到任务协作模型**。它们都有顶层 `tasks:` 与编译生成的共享 `tasks` 材料，没有系统 `goal` 阶段、材料触发器、watchers 或角色 `task_completion`；项目完成由 `project.completion` 的 `where` 条件（无 `goal`）判定。Danus、Pharos、`pharos-simple` 的 facts/glossary 只存正式记录（无 proposal，只有 verifier 可写）；Xean 的 `proposals`/`review_feedback` 是普通领域材料；两个论文模板只剩 `tasks` 与 `manuscript`。下文保留历史核对记录与上游原状说明；涉及这些模板的当前行为以任务模型为准，核心 `research`/`api`、`review-and-finalize`、`blank` 仍保留原生 proposal/flow/trigger 示例。上游归档与原始提示词未被改写。

## 对照来源与范围

| 方案 | 原项目固定提交 | 核对的科研内容与处理 |
| --- | --- | --- |
| Danus | [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c) · 6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c | main/worker/verifier 原契约、研究技能、通用 glossary、gateway.fact_submit 与 factgraph.add。现迁移为 `tasks:` 任务协作模型：`research`/`helper`/`review_fact`/`review_definition`/`recheck` 任务，facts 仅存已验证事实，glossary 仅存 accepted 定义，verifier 冷启动独立审核并用通用 state 工具写入结果，main 内部维护目标/路线并在 `project_status` 结项；保留原科学段落与九种方法 |
| Pharos | [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445) · aa0b72e4a7211311a3156ef7d993cd3be9f57445 | main/worker/verifier、prior-work/route-plans/human-interaction/checkpoint/compute 与实际提交流程。现迁移为任务协作模型：`research`/`helper`/`review_fact`/`review_definition`/`recheck` 任务、facts/glossary 仅存正式记录、无 goal/触发器；保留指导原话/摘要、禁用出处、九节检查点、改派前报告规则和有界多项式计算。`pharos-simple` 复用同一底座并增加猜想留言板与六种猜想任务 |
| Xean | [chaoxu/xean](https://github.com/chaoxu/xean/tree/26669ebb071f8fc13e8a51f66a474d7ce9af387a) · 26669ebb071f8fc13e8a51f66a474d7ce9af387a | 原探索与四类核验指令、statement-only 盲证明与 reconstruction。现迁移为 `tasks` 5 类任务：`exploration`、`review_source`、`review_correctness`、`review_requirements` 与 `blind_review`（`statement → proof → reconstruction`）；原 `goal`/`exploration_tasks`/`proof_tasks`/`review_tasks` 已删除，`proposals`/`review_feedback` 仅作普通领域材料。保留探索—协调—核验交替、默认 10 轮、协调者提名、verify_on_solution 与可信外部核验；核验者只读绑定任务投影 |
| Virtual Lab | [zou-group/virtual-lab](https://github.com/zou-group/virtual-lab/tree/8a3a4fd9ccc0cd297bd523751e03bc9527c91832) · 8a3a4fd9ccc0cd297bd523751e03bc9527c91832 | 原角色、prompt fragments、讨论/批评/修订/汇总、重复会议的输入隔离。现迁移为 `tasks` 4 类发言任务，结果必填 active `turn` 引用，发言者只见绑定任务允许字段（隐藏 `meeting_ref`/`context_refs`）；`lab_status` 结项。原 `turn_tasks` 与触发器已删除，原科学指令保留 |
| STORM | [stanford-oval/storm](https://github.com/stanford-oval/storm/tree/fb951af7744dab086e34962e9bc6fe878e145f83) · fb951af7744dab086e34962e9bc6fe878e145f83 | 原 signature 指令、多视角访谈、问题检索、基于来源回答、提纲和分节写作。现迁移为 `tasks` 11 类任务，输入保留原字段并隐藏 `input_refs`，结果必填 `summary`、可选 `result_refs`；`campaign` 结项。原 `work_items` 与触发器已删除；恢复的原参数、纯/有视角分支、真实相关页目录、严格阶段输入和导语/去重同输入由任务与提示词承载 |
| SciAgents | [lamm-mit/SciAgentsDiscovery](https://github.com/lamm-mit/SciAgentsDiscovery/tree/c5c30451b29cba813a11b5ce078909a214dad9f2) · c5c30451b29cba813a11b5ce078909a214dad9f2 | 原 system/user prompts 与 12 科研阶段：七次扩展基于原假说、末两阶段针对相同受批评草案。现迁移为 `tasks` 6 类任务（`ontologist`/`scientist`/`expander`/`critic`/`modeling`/`experimental`），隐藏 `input_refs`/`path_ref`，结果必填 `output_ref`；`campaign.protocol_complete` 结项。原 `work_items` 与触发器已删除，保留输入关系与七字段，不将未验证假说晋升为事实 |
| Aletheia | [google-deepmind/superhuman](https://github.com/google-deepmind/superhuman/tree/9b620a92886b3a7655b30ddcfe36e725e9596509) · 9b620a92886b3a7655b30ddcfe36e725e9596509 | 公开 README、题面及修订/核验材料；生成、correct/minor_fixes/critically_flawed 分支与有限尝试。现迁移为 `tasks` 3 类任务（`generate`/`revise`/`verify`）；verifier 对 `candidates` 仅投影元数据，正文来自绑定任务；`problems.finished` 结项。原 `goal`/`work` 与触发器已删除。保留原文摘录，运行提示词是方法重建，不声称拿到了未公开的内部系统提示词 |

Danus/Pharos 另外从 GitHub 下载上述固定提交的源码到临时目录核对：已有归档中分别 90、66 份可对应原文件的 SHA-256 全部匹配。补存同提交的 core/factgraph.py、gateway/server.py 并登记 manifest，已有原文件不改写。其余方案依照项目内已固定、带校验清单的原始资料核对；没有混用远端最新分支。七个带上游归档的研究配置原文校验与模板初始化均纳入回归；`software_team`、`film_crew`、`public_opinion` 另有各自的上游清单，两个论文模板保留简化 Flow 与文献工具。

## 具体差异与修正

| 问题 | 原项目行为 | 当前处理 |
| --- | --- | --- |
| 新权限与旧提示词脱节 | worker 经验证入口提交事实，不能直写 | **Danus、Pharos、`pharos-simple`**：任务为唯一协作对象；worker/main/helper 对 facts/glossary 只读，只有 verifier 可在审核任务通过后通过通用 state.append 写 facts/glossary；worker 通过 `review_fact` 任务提交候选，无 `state.propose`。`pharos-simple` 的 proof/refute 岗位也可创建 `review_fact` 任务，但仍不能直接写事实。**其余已迁移模板**：候选或阶段产物位于任务输入，正式结果由具备写权限的角色用 `state.*` 写入后通过 `task.reply` 提交；Xean 的 `proposals`/`review_feedback` 仅是普通领域材料，不启用 proposal 审批。未迁移的核心 `research`/`api` 等仍保留原生 proposal/flow 示例 |
| glossary 只是“存在” | Danus 检查当前/前提/项目/通用定义；接受事实后合并其引入定义 | 通用词表必读、main 必读项目种子、worker/verifier 明确检查定义并查询；接受事实后 verifier 原生 append glossary，source_refs 指回事实，后续 glossary_refs 复用 |
| 每个定义先单独审核造成偏离 | 原 fact 的 glossary_introduces 随事实一起接受、进入项目词表 | 三个任务模板的新定义直接放 `review_fact` 输入 `definitions`，通过后 verifier 登记 glossary；独立定义用 `review_definition` 任务，不强迫两次审批（Danus 另有 `GLOSSARY.json` 种子） |
| 任务晋升立即停止审核轮 | 原入口接受后仍完成词表合并 | 三个任务模板的 verifier 先在通用 state 中写入 facts/glossary，再完成回帖/状态等交接，最后 `task.reply(accepted, output=完整报告, evidence_refs=[实际写入记录])`；无需 after_round/task_completion |
| 原科学契约被过度摘要 | 自适应九种方法、持续深研究、死路共享、修复与严格审核 | native 提示词恢复原科学段落，只对工具/路径/输出和交接做必要替换；原 prompts 与 archive 逐字保留 |
| 审核另复制事实 | 原科学正文应保持，结果可被稳定引用 | 三个任务模板的候选位于 `review_fact` 任务的 `domain.input`；verifier 审核通过后以通用 `state.append(facts)` 写入同一命题与证明，报告在任务阶段结果 `domain.stage_results`；不通过只回复 needs_revision/rejected 报告，修订另建平级任务（不再有 proposal 同 ID 晋升） |
| 主控只有证据路线 | 原 main 有持续 speculative lane 与 evidentiary worker lane | 三个任务模板的 `helper` 任务（dedicated）承载有界辅助，结果 `evidence_status=unverified` 存于任务结果，不能写 facts；`research` 任务承载证据生产。`pharos-simple` 另有六类 conjecture 任务与数值/证明/反驳岗位 |
| Pharos 战略记录不完整 | 专家原话与摘要持久保存，禁用出处、所有路线历史与完整检查点 | expert_guidance 与 checkpoints 普通列表；main 独写，worker 无检查点读权；verifier 可读禁止出处指导，main 改派前先读 worker_reports |
| graph_links 说明过时 | 应保留完整事实依赖 | predecessors 为完整声明，现有 graph_links 派生网页显示关系，不写实际 edge；不再要求为网页重复造边。state.query relation 仍只查真实 edge，科学影响分析用引用字段查闭包 |

术语登记不证明对象存在或性质。Pharos 按原规则仅把长期共享记号写入词表，临时变量在 statement/proof 定义，避免词表膨胀。Danus 种子 {} 合法，不为演示的空种子凭空制造公共定义；`pharos-simple` 沿用事实 `definitions` 与 `review_definition` 审核。

## 程序保证和角色责任

**所有已迁移任务模板**共享的程序保证：任务类型/输入/结果/outcomes 合同校验、任务绑定与 `task.reply` 阶段推进、`create_roles`、任务优先级/状态与 `dedicated`/`assigned`/`claimed` 派发、字段投影、直接引用条件、证据引用必须可读且满足 `require_evidence`/`evidence_must_be_written`。各模板另有具体保证：Danus/Pharos/`pharos-simple` 只有 verifier 可写 facts/glossary，且 accepted 必须带实际写入记录的证据，main 独有 `project_status` 结项，`pharos-simple` 还检查猜想裁决所需的同主题回复与匹配事实；Xean 的 `blind_review` 按 `statement → proof → reconstruction` 推进，`proof` 字段 ACL 隐藏笔记与报告，`search_runs.finished` 校验完成证据为 `campaign.accepted` 或已完成的 `exploration` 任务；Virtual Lab 校验 active `turn` 引用；STORM 的 `done` 要求实际写入证据、`blocked` 要求理由；SciAgents 校验必填 `output_ref`；Aletheia verifier 对候选只投影元数据、`verify` 结果必填 `review_ref` 且三个判决都要求理由与证据；团队模板校验 `done`/`blocked` 与 `delivery.accepted`；两个论文模板校验任务结果合同，`paper-handoffs` 还钉住稿件版本并在过期时拒绝。**未迁移的核心模板**仍由核心强制 schema、逐材料/记录/字段权限、可信作者、执行前模型准入、材料触发与 `task_completion`；声明 `proposal` 的材料继续支持 pending 隔离、当前 proposal_revision 与同 ID 原子晋升。代码没有项目名称分支。

角色负责定义覆盖的语义检查、独立审核、零错误/零缺口判断、报告与本稿匹配、事实通过后的词表登记、科学依赖闭包、任务优先级/路线判断和完成目标的充分性。任务模板中 verifier 在 accepted 前先写入 facts/glossary 并引用实际记录；若事实已写入但任务回执中断，恢复时复用已写记录而非重复 append；若事实 definitions 漏登，可通过 `review_definition` 任务补齐。`pharos-simple` verifier 还需在事实写入后正确更新猜想的核验回帖与首帖状态。上述补查和词表登记是明确提示词职责，不冒充自动数据库触发器。

## 保留的实现差异

- 使用原生异步任务而非同步 fact_submit。**Danus、Pharos、`pharos-simple`** 候选存于 `review_fact` 任务，审核/复查/辅助报告都是任务阶段结果，不设 review_feedback/helper_results/recheck_reports；候选未通过前只能探索不依赖它的分支。其它已迁移模板也不再为报告或阶段产物另建旧状态材料，但 **Xean 保留的 `review_feedback` 是普通留言板**，用于围绕 `proposals` 记录组织驳回与补充说明，不是提案审批或审核报告材料。
- 不执行原 glossary 正则预检或原 P1/P3/P5 regex 服务，相关语义检查在完整审核提示词中，代码不宣称自动发现未定义符号。
- main 持续按框架轮次做控制复盘、恢复与重大变化做宏观审计；没有原时钟守护服务，不保证精确 30 分钟/4 小时唤醒时序。
- 不复制 BM25、seen 缓存、内容 hash、文件目录、上游数据库、网页、进程管理和自动失效级联。当前引用、检索和展示使用本框架；原生不足的真实外部检索/有限计算仍由已有工具执行。
- Pharos/`pharos-simple` 实际计算能力限于 polynomial_probe；没有伪造原任意程序计算或论文/TeX/PDF 排版服务。下载、正文阅读和网页目录读取复用执行端实际开放的原生能力；方案不重复封装，也不因未声明方案工具就断言缺少能力。这些差异保留在配置说明中，不声称完整端到端复现。
- 科研完成信号不自动发布论文或对外成果；公开材料不足的 Aletheia 不声称原内部提示词等价。

## 验证与使用范围

以下为迁移前后的回归记录：tests/test_upstream_profile_fidelity.py 等用真实 Node、Runtime、SQLite 和实际 state.* 权限检查词表种子、通用词表、事实接受后词表登记、前提不可作正式依赖、旧审查不能批准新稿、helper 无报告不能 done 等。Danus、Pharos、`pharos-simple` 以及 Xean、Virtual Lab、STORM、SciAgents、Aletheia、团队与论文模板的相关测试已迁移到任务系统；未迁移的核心模板仍覆盖 proposal/flow/trigger 路径。当前验收以任务测试、`validate`/`doctor` 与初始化检查为准。

额外检查“写入事实 → 词表登记 → `task.reply` → 执行确认退出后任务关闭”，以及 helper 任务返回 `unverified` 报告后关闭，不产生事实。

测试的科学判断使用受控输入，不发送真实模型推理请求，不证明模型必然遵守提示词或数学结论正确。实际运行的 glossary 登记和战略整理仍取决于角色按恢复后的契约执行。本次第一轮回归 533 项全部通过（0 跳过），7 套 wheel 模板安装复验通过；二次修正后的当前结果见下方复验记录。完整结果见 [verification-results.json](verification-results.json)、[install-verification.json](install-verification.json) 与 [verification.md](verification.md) 的本次核对部分。

## 已有课题迁移

新模板已同步 examples 与 profiles wheel 资源；源码默认从 config_sources.toml 指向 examples。新建课题立即采用新方案，已复制到课题的既有方案不会被静默改写。

Danus/Pharos/`pharos-simple` 从“材料 proposal/反馈/goal 阶段”迁到任务协作，Xean、Virtual Lab、STORM、SciAgents、Aletheia、三个团队模板与两个论文模板也分别从旧 `goal`、各自的任务/工作项材料、材料触发器或 `workflow`/watcher 迁到 `tasks:`；这些都属于实质 schema 变化。建议新建课题方案，旧库只读保留；不要仅覆盖旧 YAML 后继续写旧数据库。迁移需明确：

1. 旧 facts/glossary proposal 与 `review_feedback` 不自动变成新任务；候选正文核对后可重新创建 `review_fact`/`review_definition` 任务审核，旧反馈只作历史材料。
2. 已核验事实按原证明、直接前提、出处及定义核对后，经独立审核写入新 `facts`（不再带 proposal_ref）；引用关系重写为真实记录 ID。
3. 已接受事实中引入的项目定义建立 `glossary` accepted 记录并指向准确事实来源；本轮 `_merge_glossary` 语义由 verifier 在 `review_fact` accepted 时通过通用 state 工具执行。
4. 旧的 `assignments`、`helper_tasks/helper_results`、`recheck_tasks/recheck_reports`、`local_memory`、`goal` 不迁移为任务树或系统目标；需要继续的工作创建平级任务，个人草稿迁入实例 workspace。
5. `project_status` 的完成标记不自动继承；旧库、预算、模型准入与实测记录全部保留，不自动重跑既有付费课题。
6. Xean 删除 `goal`/`exploration_tasks`/`proof_tasks`/`review_tasks`，由 5 类 `tasks` 任务承载，`proposals`/`review_feedback` 只作普通领域材料；Virtual Lab 删除 `goal`/`turn_tasks`；STORM 与 SciAgents 删除 `goal`/`work_items`；Aletheia 删除 `goal`/`work`；三个团队模板删除 `goal`/`states/tasks.yaml`；两个论文模板删除旧 `workflow`/watcher/材料触发器并改为 `tasks` + `manuscript`。旧记录不会被自动改写成任务阶段结果。
7. 未迁移的核心 `research`/`api`、`review-and-finalize` 与 `blank` 保持原生 proposal/flow/trigger 行为不变。

没有另写业务数据迁移器或上游工具兼容层；具体科研关系须由操作者核对后决定采用。


## 二次源码审计（同日继续）

重新逐段检查原控制器的实际传参、分支和默认值，发现第一轮“保留的差异”中仍有可用原生配置修正的科研偏差。本轮仍不运行上游控制器；为精确保留“可用未核验笔记探索，但不可引用死笔记”，只扩充了通用 reference_where.status 允许状态列表。

| 审计项 | 原项目出处 | 修正与实际证据 |
| --- | --- | --- |
| 具体实例任务缺少自身身份输入 | 原 worker kickoff 明示 worker 名称 | 运行器提供只读自身 instance_id；Danus/Pharos/`pharos-simple` worker 据此匹配 assigned 的 `research` 任务 target、查看自己创建的审核任务；main 从可信 author 得到研究者身份。不新增专用身份工具 |
| 主控连续思考被每轮冷启动截断 | Danus/Pharos main 契约 persistent Goal | main 用框架已有 session.resume 并内部维护目标/路线（三个任务模板都没有系统 goal 对象，未完成思考写私有 workspace）；worker/helper/verifier 保持新会话 |
| 主控私有偏好/普通消息污染科学输入 | verify/launcher.py 的 build_prompt 只传 statement/proof；worker 的 TASK/shared-stores 输入 | OPERATOR 与普通用户消息只给 main；verifier 不读取总课题。实际准入 prompt 和 state/read_asset 拒绝测试，Pharos 禁用出处指导保留 |
| 通用下载/阅读不应在方案重复封装 | worker/search-math-results 与 verifier 的外部结果核对 | 论文下载、正文阅读、网页访问复用执行端已有原生能力，保留真实版本、出处及已读范围要求；未开放或失败时明确缺口，不新增方案读取工具 |
| Pharos helper 无法读取被指定摘要的报告 | main 契约 helpers save context / worker_report 规则 | helper 可读 route_board/worker_reports（`pharos-simple` 另可读 conjectures）；worker 只读本人报告且不读主控路线板；实际跨实例 ACL 测试 |
| 替换事实漏掉新定义回流 | core/factgraph.py add → _merge_glossary | recheck 的事实 replacement 提交后也按新事实 ID 登记定义，再结束任务 |
| Xean 常驻并行探索且没有原上限 | workflow.ts next/collect；settings.ts maxExplorerTurns=10 | 当前由 `tasks` 的 `exploration` 任务与 `search_runs` 普通材料承载：固定题面、任务化探索、先核验后下一轮、失败重试不占新科学轮、最后一轮核验后才 turn-limit。耗尽不写假 accepted |
| Xean 提名权被转交 explorer | policy/prompts.ts coordinatorCall；workflow collect(coordinator) | coordinator 可按笔记摘要创建尝试，不要求 explorer 先提交包装候选；科学作者仍是原笔记作者 |
| Xean 核验者能读取整库证明 | policy/prompts.ts reading 只构造当前笔记与支持闭包 | 当前 `tasks` 的 `review_*` 任务输入保存精确原文包，`blind_review` 的 `proof` 阶段字段 ACL 只保留 `problem`、`completion_criteria` 与 `stage_results`（`targets`/`premises`）；notes/facts/proposals/proofs 对核验角色只开放元数据，不能取无关证明补缺口 |
| Xean 丢失详细摘要与提交系统核验凭据 | contracts.ts detailedSummary/externalVerification；support.ts reconstructionInput | notes 增加 detailed_summary/external_verification；explorer 字段权限禁止自认证；只认可信输入与有效支持，直接目标仍须独立重构 |
| Xean 独立 FAIL 后还要等新撤回申请 | state.ts 的 dead/verified 投影 | coordinator 依据独立 FAIL/死前提立即作废受影响事实，不额外要求 explorer 包装请求。可选撤回建议仍保留 |
| Xean live-note 的程序条件只剩口头规则 | contracts.ts explorerResultFor；project 的 verified/dead 定义 | notes 引用允许 active/unreviewed 或 active/verified，拒绝 dead；facts 支持须 verified。用通用状态允许列表表达，不错误禁止探索期未核验支持。source/correctness 后立即登记 verified，requirements FAIL 保留该数学状态 |
| STORM 总视角数量和默认参数漂移 | persona_generator.py generate_persona；engine.py RunnerArguments | 默认3生成视角另加 Basic fact writer、3轮、3查询、search_top_k=3、retrieve_top_k=3，去重默认false；测试从原 AST 默认值对照配置 |
| STORM 无视角仍加载有视角指令 | WikiWriter.forward 的 persona 分支 | interviewer_plain 加载原 AskQuestion；interviewer 加载原 AskQuestionWithPersona，由 `tasks` 的两个 dedicated 任务类型分开，不新增科学调用 |
| STORM 相关页面必须真读 | CreateWriterWithPersona.forward | 使用执行端原生浏览/阅读取得实际标题与目录，再交 perspectives；失败时 N/A，不根据推荐 URL 编造内容，不另加工具 |
| STORM 阶段角色能读取其它视角证据 | TopicExpert/WikiWriter/WriteOutline 实际参数 | 每次 evidence_text 只带选定原摘录；来源全文只有 coordinator 可读，科学角色只读元数据。普通消息只给 coordinator |
| STORM 导语与去重变成改写链 | article_polish.py PolishPageModule.forward | 两者独立读取同一原始正文，不把 lead 传给 polisher；最终再合并。naive outline 也只接收 topic，不读访谈 |
| 新用户问题沿用旧示例议程/图 | 原 run_meeting 的 agenda 入参、research_generation 的实际图路径 | VL 首次冻结前核对实际题目并形成相关议程；SciAgents 无相关路径时明确输入缺口，不能换标题完成示例。原会议/12阶段顺序不改 |

新增 test_upstream_profile_second_pass 的场景使用真实准入、SQLite、任务/触发和字段权限；科学判断受控；测试还核对 Danus/Pharos/STORM 不再注册本轮新增的通用读取代理，而原文阅读、版本定位及不可用缺口仍是明确流程要求。这不代替执行端实际原生能力的验证。第一轮现有测试也改为符合新的独立输入边界，没有把弱化旧断言当作修复。任务迁移后的任务/字段投影测试见各模板专项测试。

对未修改的科学方法再次逐项核对：Virtual Lab 的 N=0、N>0、个人批评修订、独立重复、最终总结合并；SciAgents 原非自动化 research_generation 的12阶段、七次扩展不互相反馈以及末两阶段同输入；Aletheia 论文 §2 与图1 的 correct/minor fixes/critically flawed 分支及公开源码保真范围，均与现有配置对应。Aletheia 图1出处为 [arXiv 2602.10177v3](https://arxiv.org/html/2602.10177v3#S2)，内部 Deep Think 编排未公开，不能宣称复刻。

最后复查按六个维度进行：原科学指令、逐阶段实际输入、可调用工具/资料、权限与独立性、错误/修订/撤销、停止与恢复。已核对的来源与对应实现都在本表和测试中；后续只把必要平台差异保留为限制，不再将可修正的科学流程遗漏归入“实现差异”。原源码、原提示词、许可及来源哈希全部保持。


收束复查继续覆盖字段级信息边界：不把外部认证 report 当成普通元数据暴露给无关核验；STORM 来源的科学内容和书目信息都通过本次 evidence_text 给出，库外只留身份等最小元数据。原文和实际默认参数另有校验，没有将“原文件保存着”当成运行期使用证据。对架构必然不同的调度/缓存、可配置模型、闭源内部编排及 Pharos 通用计算环境仍明确保留差异；不声称随机模型输出、调用量或科研成绩相同。




## 用户补充约束：复用执行端通用能力

本轮曾接入已有 read_arxiv 到 Danus/Pharos，并新建 wikipedia_outline 给 STORM，合计涉及两种工具。用户指出执行端已经提供通用下载和阅读功能后，这两项新增接入已撤回，新增 pypdf 依赖声明与对既有 Aletheia 读取器的 PDF 扩展也一并撤回。Aletheia 原本存在的 HTML 读取器恢复到本轮之前的实现，没有把它说成本次新增。

科研流程仍要求取得实际论文/页面，核对版本、定义、条件与证明；通过执行端实际开放的原生浏览、下载及文件阅读完成。不能仅因方案工具列表里没有读取器，就断言执行端不具备阅读能力。某执行端若未开放或发生读取错误，明确记录缺口，而不在每份科研方案中重建一套通用工具。

本轮保留的改动集中在状态、权限、实际科研输入、角色交接和原默认条件。没有新增科研工具类型；原有专用检索/有界计算声明沿用。


最终交付验收：独立源码快照完整回归 **563 项全部通过，0 跳过**；七套独立 wheel 模板复验通过，514份未替换模板文件逐字匹配。三个 wheel 均不含编译缓存。本次修改涉及的1101份配置/相关核心代码/测试与工作区逐字一致；其它会话的界面或网络编辑不冒充已冻结。只读自身 ID 的具体分配查询、14项二次行为场景及前提状态双节点确认均已复核。用户补充后新增的下载/读取工具接入已撤回，通用操作复用执行端能力。最后复查未再发现新的可修正科研流程差异，必要的平台差异和模型责任仍明确保留。完整证据见 verification.md、verification-results.json、install-verification.json 与 fidelity-source-verification.json。

## 协作模板与留言板复核

2026-11-27 复核了配置目录登记的方案；下表记录当前职责与迁移后的任务/留言板形态，团队、科研、论文模板的现行配置均已改用顶层 `tasks:`。三套团队模板每个执行角色的本轮提示都包含项目原题和本岗位方法，按岗位准入访问归档原文。由工作台派工的角色采用当前状态工具，固定版本的原文件、许可与哈希另行保存。该轮实测数字属于当时快照，任务迁移后的测试结果以 [verification.md](verification.md) 为准。

| 模板与对照 | 核对后的行为 | 留言板 |
| --- | --- | --- |
| 大型程序开发 · [MetaGPT 默认团队](https://github.com/FoundationAgents/MetaGPT/blob/11cdf466d042aece04fc6cfd13b28e1a70341b1f/metagpt/software_company.py) | `tasks` 的 product/analyst/architect/developer/integrator 任务；区分问答、PRD、设计、分析与工程交付。工程师依据实际基线、接口和增量要求开发；集成人员提供可复验的合并与检查。`delivery.accepted` 结项。 | 普通 `discussion` 留言板；任务输入 `domain.topic` 可绑定唯一可回帖主题（`reply_assigned`）。同一跨模块接口或缺陷共用首帖；受影响岗位带着实际文件或测试版本回复。 |
| 短片制作 · [ViMax 工作流程](https://github.com/HKUDS/ViMax/blob/fd4b72e7731be6e5f88486206d25ea59849b0285/prompts/workflow.md) | `tasks` 的 writer/artist/editor 任务；区分创意、成稿与小说路线。支持文字规划结束，也支持人物参考、父机位、候选画面对比、首尾帧与合成；可保留原声或指定全片配乐。`delivery.accepted` 结项。 | 普通 `discussion` 留言板；任务输入 `domain.topic` 绑定回帖主题。同一场次的连续性争议和返工沿用主题。脚本、镜头版本和成片由各自材料保存。 |
| 舆情分析 · [BettaFish 三路协调](https://github.com/666ghj/BettaFish/blob/b67928ff1ce515dd7672408221fb1e9500d0972d/ForumEngine/monitor.py) | `tasks` 的 news/media/insight/reporter 任务；三路独立分段检索与反思，各自提交报告；编辑选择原模板，核对章节、证据和局限，输出可编辑报告及按需导出件。`delivery.accepted` 结项。 | 普通 `discussion` 留言板；三路调查任务通过 `domain.topic` 绑定同一主题首帖；同题并行发布段落初稿、补证修订，每五条研究发言归纳；报告引用具体帖子。 |
| 通用研究 · 工作台原生（核心 flow/proposal 示例） | 协调岗位读取实际题面、有效任务及已提交研究进展；当前阶段模板在主节点默认启用该岗位；正式审核意见与任务完成由审核角色提交。 | 普通 `discussion`/`tasks`/`proposals` 材料；同一任务关联同一主题，独立问题可开新题。审核者可在已有开放主题澄清。 |
| Pharos | 主控根据研究者最新轮报、历史路线及检查点决定后续分工。 | 同一实例跨轮延续自己的主题，其他研究者不能读取其报告。 |
| `pharos-simple` | 主控与常驻独立研究员组织猜想提出、数值检查、证明、反驳、从属研究和裁决复核；各岗位按绑定任务交回主题/回复/计算。 | `conjectures` 留言板保存首帖与回帖；只有 verifier 能修改首帖的「活跃/已证明/已否定」状态，且证据须含同主题回复与匹配事实。 |
| Xean | `tasks` 的 `exploration`/`review_source`/`review_correctness`/`review_requirements`/`blind_review`；原问题、支持前提与独立核验材料按角色和字段投影隔离。 | `review_feedback` 是普通留言板，按 `proposal_ref` 关联普通 `proposals` 记录；驳回、补证和追加说明共用主题，重新提交使用新记录。盲证与独立审查不读反馈；无 proposal 审批工作流。 |
| Danus | 主控创建/读取 `research`/`helper`/`recheck`/`review_definition` 任务；研究者以 `review_fact` 提交候选；核验者冷启动审核并通过通用 state 工具写 facts/glossary。 | 审核/复查/辅助报告保存在任务阶段结果；无 review_feedback、无 goal 阶段、无任务树。`research` 为 assigned 任务，由运行器绑定给常驻 worker；`helper`/`review_fact`/`review_definition`/`recheck` 为 dedicated 一次性任务。 |
| Virtual Lab | `tasks` 的 4 类发言任务；保留通用团队/个人会议的发言次序、批评修订、独立重复和最终总结合并；`lab_status` 结项。 | 无留言板；发言按会议与任务选材，字段投影隐藏 `meeting_ref`/`context_refs`，维持不同重复间的输入隔离。 |
| STORM | `tasks` 的 11 类任务；多视角分别访谈、检索并形成有引文的文章，相同初始正文分别用于导语与润色；`campaign` 结项。 | 无留言板；各视角从自己的任务接收授权上下文，`input_refs` 对科学角色隐藏。 |
| SciAgents | `tasks` 的 6 类任务；路径、初始假说和各阶段产物有明确引用，七次扩展读取同一初始假说；`campaign.protocol_complete` 结项。 | 无留言板；保留分阶段输入和 `output_ref` 结果，隐藏 `input_refs`/`path_ref`。 |
| Aletheia | `tasks` 的 `generate`/`revise`/`verify`；公开材料支持生成、独立核验、小修或重启以及次数上限；`problems.finished` 结项。 | 无留言板；核验通过绑定任务与候选元数据投影交接，未公布的内部系统提示不可核对。 |
| `paper-simplification` | `tasks` 的 `paper_simplification`（`simplify ↔ review` 两阶段）；简化员三步 Flow 逐节改写并 `state.replace` 清稿，审核员独立复核。 | 无留言板；只有 `tasks` 与 `manuscript`，审核员只读稿件元数据与 `domain.text`。 |
| `paper-handoffs` | `tasks` 的 `simplify_manuscript`/`review_manuscript` 两级交接，输入 `pin: true` 钉住稿件版本；`review_manuscript` accepted 结项。 | 无留言板；只有 `tasks` 与 `manuscript`，审核员只读稿件元数据与 `domain.text`。 |

**程序与角色的分工。** 写入时校验任务输入/结果/outcomes 合同、`task.reply` 阶段推进、引用可见性、字段投影、任务回帖范围、五个不同研究帖的分类、同主题及原作者岗位、代码检查退出码和文件版本。原题究竟只要求文档还是完整软件、同题发言是否已由主持人处理过、证据是否支撑结论与结果是否合格，由对应角色判断。上游的专有执行环境、数据采集部署、模型权重和供应商配额须由节点准备。BettaFish 的平台数据入口使用共享的 QueryResult 导出；工作台成果支持 Markdown、HTML 与 PDF，原仪表板交互组件采用当前材料页呈现。ViMax 的小说分块与上下文选取通过任务和文件完成。留存公开提示并不保证不同模型给出相同作品或结论。

**验证路径。** test_team_fidelity 检查实际轮次的提示、限定的原文读取、按主题交接、五帖归纳、文档/成片的不同结束条件、受权的外部检索及文件导出。test_board_permissions、test_xean_profile_invariants、test_virtual_lab_profile、test_storm_profile、test_sciagents_profile、test_aletheia_profile、test_paper_simplification、test_paper_handoffs 与其它科研案例测试覆盖跨题拒绝、历史记录、盲审、独立重复、失败修订与完成信号。影像测试真实合成有声片段、静帧与竖幅 MP4 并解码音频；外部生成接口以受控服务回执验证请求和真实图片数据。工作台浏览器验收在隔离项目内完成。

新建项目可直接选择更新后的模板。已有课题保存其采用时的方案版本；有状态字段差异时，在同一工作台项目另行采用新版智能体方案，保留原方案及其记录。普通提示词与权限更新沿用共同配置发布规则。

**该轮历史实测结果（2026-11-27 快照；当前计数以 verification.md 为准）。** 全量 1,276 项回归及 36 项前端测试通过。两个安装包中的 764 份模板文件与案例逐字比对，随后从包内资源分别创建 11 个隔离项目。桌面和手机尺寸下均能由主持帖的依据链接打开调查原帖。另在本机加载 BettaFish 使用的公开五级情绪模型，对三条自拟文本执行推理，得到正面、负面、中性三项结果。该检查验证模型加载、实际推理及逐条概率输出；调查结论仍取决于真实样本和人工核验。[模型验收版本](https://huggingface.co/tabularisai/multilingual-sentiment-analysis/tree/eea032081f8d247b4303ef3565e7cec1b6f201c9)
