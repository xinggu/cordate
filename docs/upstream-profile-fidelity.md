# 默认科研方案：上游行为核对与提案权限适配

本次对照对象是别人的原始智能体项目及其固定版本，不是本框架旧版配置。遵循用户要求：尽量保留原提示词，以原生状态、角色、权限和触发实现科研流程，采用简单方案。没有修改状态存储或移植上游科研控制器；框架只补充了完成当前轮交接、引用状态允许列表，以及只读自身实例标识这三项通用小能力。

## 对照来源与范围

| 方案 | 原项目固定提交 | 核对的科研内容与处理 |
| --- | --- | --- |
| Danus | [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c) · 6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c | main/worker/verifier 原契约、研究技能、通用 glossary、gateway.fact_submit 与 factgraph.add。修正提案入口、词表使用和回流，恢复双探索通道、研究深度、反馈与严格审核 |
| Pharos | [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445) · aa0b72e4a7211311a3156ef7d993cd3be9f57445 | main/worker/verifier、prior-work/route-plans/human-interaction/checkpoint/compute 与实际提交流程。除提案和词表外，恢复指导原话/摘要、禁用出处、九节检查点、改派前报告规则 |
| Xean | [chaoxu/xean](https://github.com/chaoxu/xean/tree/26669ebb071f8fc13e8a51f66a474d7ce9af387a) · 26669ebb071f8fc13e8a51f66a474d7ce9af387a | 原探索与四类核验指令、statement-only 盲证明与 reconstruction。二次对照真实工作流，恢复探索—协调—核验交替、默认10轮、协调者提名、verify_on_solution 与可信外部核验；保留多阶段尝试列表。核验者只读绑定原文包及引用元数据 |
| Virtual Lab | [zou-group/virtual-lab](https://github.com/zou-group/virtual-lab/tree/8a3a4fd9ccc0cd297bd523751e03bc9527c91832) · 8a3a4fd9ccc0cd297bd523751e03bc9527c91832 | 原角色、prompt fragments、讨论/批评/修订/汇总、重复会议的输入隔离。现有适配保留原科学指令；发言是科研建议而非待晋升事实，维持普通任务读写 |
| STORM | [stanford-oval/storm](https://github.com/stanford-oval/storm/tree/fb951af7744dab086e34962e9bc6fe878e145f83) · fb951af7744dab086e34962e9bc6fe878e145f83 | 原 signature 指令、多视角访谈、问题检索、基于来源回答、提纲和分节写作。二次恢复原参数、纯/有视角的独立提示词、真实相关页目录、严格阶段输入、导语/去重同输入；保持来源支持与无证据分支 |
| SciAgents | [lamm-mit/SciAgentsDiscovery](https://github.com/lamm-mit/SciAgentsDiscovery/tree/c5c30451b29cba813a11b5ce078909a214dad9f2) · c5c30451b29cba813a11b5ce078909a214dad9f2 | 原 system/user prompts 与 12 科研阶段：七次扩展基于原假说、末两阶段针对相同受批评草案。现有适配保留输入关系与七字段，不将未验证假说错误晋升为事实 |
| Aletheia | [google-deepmind/superhuman](https://github.com/google-deepmind/superhuman/tree/9b620a92886b3a7655b30ddcfe36e725e9596509) · 9b620a92886b3a7655b30ddcfe36e725e9596509 | 公开 README、题面及修订/核验材料；生成、correct/minor_fixes/critically_flawed 分支与有限尝试。保留原文摘录，运行提示词是方法重建，不声称拿到了未公开的内部系统提示词 |

Danus/Pharos 另外从 GitHub 下载上述固定提交的源码到临时目录核对：已有归档中分别 90、66 份可对应原文件的 SHA-256 全部匹配。补存同提交的 core/factgraph.py、gateway/server.py 并登记 manifest，已有原文件不改写。其余方案依照项目内已固定、带校验清单的原始资料核对；没有混用远端最新分支。所有七套原文校验与模板初始化均纳入回归。

## 具体差异与修正

| 问题 | 原项目行为 | 当前处理 |
| --- | --- | --- |
| 新权限与旧提示词脱节 | worker 经验证入口提交事实，不能直写 | facts/glossary 声明 proposal；worker read+propose，verifier read+write，main 只 propose glossary；删除这两个方案的 proposals 包装材料与旧调用 |
| glossary 只是“存在” | Danus 检查当前/前提/项目/通用定义；接受事实后合并其引入定义 | 通用词表必读、main 必读项目种子、worker/verifier 明确检查定义并查询；接受事实后 verifier 原生 append glossary，source_refs 指回事实，后续 glossary_refs 复用 |
| 每个定义先单独审核造成偏离 | 原 fact 的 glossary_introduces 随事实一起接受、进入项目词表 | 新定义可直接放 facts.definitions，一次审核后登记；独立定义仍可直接向 glossary 提案；不强迫拆成两次审批 |
| 任务晋升立即停止审核轮 | 原入口接受后仍完成词表合并 | verifier 启用 task_completion.after_round，完成登记再真实退出；main 保留中断后的恢复检查 |
| 原科学契约被过度摘要 | 自适应九种方法、持续深研究、死路共享、修复与严格审核 | native 提示词恢复原科学段落，只对工具/路径/输出和交接做必要替换；原 prompts 与 archive 逐字保留 |
| 审核另复制事实 | 原科学正文应保持，结果可被稳定引用 | 当前通用 proposal 原子晋升同 ID、作者和正文；报告记录实际 proposal_revision，退回修订保留历史，旧事件不能审批新稿 |
| 主控只有证据路线 | 原 main 有持续 speculative lane 与 evidentiary worker lane | Danus 补原生 helper_tasks/helper/helper_results；两者 helper 结果始终未验证，不能写/提案 facts，不代替 worker 证明 |
| Pharos 战略记录不完整 | 专家原话与摘要持久保存，禁用出处、所有路线历史与完整检查点 | expert_guidance 与 checkpoints 普通列表；main 独写，worker 无检查点读权；verifier 可读禁止出处指导，main 改派前先读 worker_reports |
| graph_links 说明过时 | 应保留完整事实依赖 | predecessors 为完整声明，现有 graph_links 派生网页显示关系，不写实际 edge；不再要求为网页重复造边。state.query relation 仍只查真实 edge，科学影响分析用引用字段查闭包 |

术语登记不证明对象存在或性质。Pharos 按原规则仅把长期共享记号写入词表，临时变量在 statement/proof 定义，避免词表膨胀。Danus 种子 {} 合法，不为演示的空种子凭空制造公共定义。

## 程序保证和角色责任

程序强制 schema、逐材料/记录/字段权限、可信作者、执行前模型准入、pending 提案隔离、当前提案版本、原子晋升同 ID 和正文不改写、直接引用状态条件、任务结束需真实证据。代码没有因本次适配新增项目名称分支。

角色负责定义覆盖的语义检查、独立审核、零错误/零缺口判断、报告与本稿匹配、事实通过后的词表登记、科学依赖闭包和完成目标的充分性。为避免登记中断永久漏项，main 每轮恢复检查 accepted facts.definitions，发现缺项后提出有事实出处的定义候选。该补查和词表登记是明确提示词职责，不冒充自动数据库触发器。

## 保留的实现差异

- 使用原生异步任务而非同步 fact_submit；候选未晋升时只能探索不依赖它的分支。共享审查结果在 review_feedback，不重复写另一份 verification 日志；研究者可读同伴反馈。
- 不执行原 glossary 正则预检或原 P1/P3/P5 regex 服务，相关语义检查在完整审核提示词中，代码不宣称自动发现未定义符号。
- main 持续按框架轮次做控制复盘、恢复与重大变化做宏观审计；没有原时钟守护服务，不保证精确 30 分钟/4 小时唤醒时序。
- 不复制 BM25、seen 缓存、内容 hash、文件目录、上游数据库、网页、进程管理和自动失效级联。当前引用、检索和展示使用本框架；原生不足的真实外部检索/有限计算仍由已有工具执行。
- Pharos 实际计算能力限于 polynomial_probe；没有伪造原任意程序计算或论文/TeX/PDF 排版服务。下载、正文阅读和网页目录读取复用执行端实际开放的原生能力；方案不重复封装，也不因未声明方案工具就断言缺少能力。这些差异保留在配置说明中，不声称完整端到端复现。
- 科研完成信号不自动发布论文或对外成果；公开材料不足的 Aletheia 不声称原内部提示词等价。

## 验证与使用范围

新增 tests/test_upstream_profile_fidelity.py：用真实 Node、Runtime、SQLite 和实际 state.* 权限检查非空词表种子注入、通用词表注入、事实接受后词表登记、另一实例复用、pending 定义不可作正式前提、同 ID 新版本拒绝旧审查、helper 无报告不能 done，以及 Pharos 指导/检查点隔离。已有跨方案流程、前提失效、书目补正、有限计算、无成果结案和原文校验一起回归。

额外检查“晋升 → reconcile → 审核轮仍在运行 → 词表登记 → 真实退出后任务关闭”，以及未启用 after_round 的 helper 仍按默认立即停止。

测试的科学判断使用受控输入，不发送真实模型推理请求，不证明模型必然遵守提示词或数学结论正确。实际运行的 glossary 登记和战略整理仍取决于角色按恢复后的契约执行。本次第一轮回归 533 项全部通过（0 跳过），7 套 wheel 模板安装复验通过；二次修正后的当前结果见下方复验记录。完整结果见 [verification-results.json](verification-results.json)、[install-verification.json](install-verification.json) 与 [verification.md](verification.md) 的本次核对部分。

## 已有课题迁移

新模板已同步 examples 与 profiles wheel 资源；源码默认从 config_sources.toml 指向 examples。新建课题立即采用新方案，已复制到课题的既有方案不会被静默改写。

本次 facts/glossary 状态与提案结构变化，建议创建新课题方案，保留旧库只读导出。不要仅覆盖旧 YAML 后接着写旧数据库。迁移需明确：

1. 旧 proposals 里的候选内容对应到目标 facts/glossary proposal，保留旧 ID/新引用及作者出处；旧反馈仍作历史材料，不能冒充新 revision 的审核。
2. 已审核的正式事实核对原证明、直接前提、出处及定义后导入/重审，重写真实引用。旧 proposal_ref 不再是新 facts schema 的字段。
3. 已接受事实中引入的项目定义建立 glossary 并指向准确来源；纯局部变量不升级为项目记号。
4. Pharos 将原项目战略材料按原文放入 expert_guidance/checkpoints/route_board，用户命令和普通讨论要分清。
5. 保留旧库与原报告，不自动迁移预算、模型准入、触发名额或完成状态。不自动重新运行既有付费实测课题。

没有另写业务数据迁移器或上游工具兼容层；具体科研关系须由操作者核对后决定采用。


## 二次源码审计（同日继续）

重新逐段检查原控制器的实际传参、分支和默认值，发现第一轮“保留的差异”中仍有可用原生配置修正的科研偏差。本轮仍不运行上游控制器；为精确保留“可用未核验笔记探索，但不可引用死笔记”，只扩充了通用 reference_where.status 允许状态列表。

| 审计项 | 原项目出处 | 修正与实际证据 |
| --- | --- | --- |
| 具体实例任务缺少自身身份输入 | 原 worker kickoff 明示 worker 名称 | 运行器提供只读自身 instance_id，worker 据此匹配具体分配；main 从共享记录可信 author 得到研究者身份。实际任务查询测试，不新增工具或权限 |
| 主控连续思考被每轮冷启动截断 | Danus/Pharos main 契约 persistent Goal | main 用框架已有 session.resume；worker/helper/verifier 保持新会话。实际报告 session_id 后下一轮确认为 resume |
| 主控私有偏好/普通消息污染科学输入 | verify/launcher.py 的 build_prompt 只传 statement/proof；worker 的 TASK/shared-stores 输入 | OPERATOR 与普通用户消息只给 main；verifier 不读取总课题。实际准入 prompt 和 state/read_asset 拒绝测试，Pharos 禁用出处指导保留 |
| 通用下载/阅读不应在方案重复封装 | worker/search-math-results 与 verifier 的外部结果核对 | 论文下载、正文阅读、网页访问复用执行端已有原生能力，保留真实版本、出处及已读范围要求；未开放或失败时明确缺口，不新增方案读取工具 |
| Pharos helper 无法读取被指定摘要的报告 | main 契约 helpers save context / worker_report 规则 | helper 可读 route_board/worker_reports；worker 只读本人报告且不读主控路线板；实际跨实例 ACL 测试 |
| 替换事实漏掉新定义回流 | core/factgraph.py add → _merge_glossary | recheck 的事实 replacement 提交后也按新事实 ID 登记定义，再结束任务 |
| Xean 常驻并行探索且没有原上限 | workflow.ts next/collect；settings.ts maxExplorerTurns=10 | exploration_tasks 和 search_runs 普通材料：固定题面、任务化探索、先核验后下一轮、失败重试不占新科学轮、最后一轮核验后才 turn-limit。耗尽不写假 accepted |
| Xean 提名权被转交 explorer | policy/prompts.ts coordinatorCall；workflow collect(coordinator) | coordinator 可按笔记摘要创建尝试，不要求 explorer 先提交包装候选；科学作者仍是原笔记作者 |
| Xean 核验者能读取整库证明 | policy/prompts.ts reading 只构造当前笔记与支持闭包 | review_tasks 保存精确原文包；notes/facts/proposals/proofs 对核验角色只开放元数据，不能取无关证明补缺口；盲证仍只见原题与 targets/premises |
| Xean 丢失详细摘要与提交系统核验凭据 | contracts.ts detailedSummary/externalVerification；support.ts reconstructionInput | notes 增加 detailed_summary/external_verification；explorer 字段权限禁止自认证；只认可信输入与有效支持，直接目标仍须独立重构 |
| Xean 独立 FAIL 后还要等新撤回申请 | state.ts 的 dead/verified 投影 | coordinator 依据独立 FAIL/死前提立即作废受影响事实，不额外要求 explorer 包装请求。可选撤回建议仍保留 |
| Xean live-note 的程序条件只剩口头规则 | contracts.ts explorerResultFor；project 的 verified/dead 定义 | notes 引用允许 active/unreviewed 或 active/verified，拒绝 dead；facts 支持须 verified。用通用状态允许列表表达，不错误禁止探索期未核验支持。source/correctness 后立即登记 verified，requirements FAIL 保留该数学状态 |
| STORM 总视角数量和默认参数漂移 | persona_generator.py generate_persona；engine.py RunnerArguments | 默认3生成视角另加 Basic fact writer、3轮、3查询、search_top_k=3、retrieve_top_k=3，去重默认false；测试从原 AST 默认值对照配置 |
| STORM 无视角仍加载有视角指令 | WikiWriter.forward 的 persona 分支 | interviewer_plain 加载原 AskQuestion；interviewer 加载原 AskQuestionWithPersona，用已有角色/触发分开，不新增科学调用 |
| STORM 相关页面必须真读 | CreateWriterWithPersona.forward | 使用执行端原生浏览/阅读取得实际标题与目录，再交 perspectives；失败时 N/A，不根据推荐 URL 编造内容，不另加工具 |
| STORM 阶段角色能读取其它视角证据 | TopicExpert/WikiWriter/WriteOutline 实际参数 | 每次 evidence_text 只带选定原摘录；来源全文只有 coordinator 可读，科学角色只读元数据。普通消息只给 coordinator |
| STORM 导语与去重变成改写链 | article_polish.py PolishPageModule.forward | 两者独立读取同一原始正文，不把 lead 传给 polisher；最终再合并。naive outline 也只接收 topic，不读访谈 |
| 新用户问题沿用旧示例议程/图 | 原 run_meeting 的 agenda 入参、research_generation 的实际图路径 | VL 首次冻结前核对实际题目并形成相关议程；SciAgents 无相关路径时明确输入缺口，不能换标题完成示例。原会议/12阶段顺序不改 |

新增 test_upstream_profile_second_pass 的场景使用真实准入、SQLite、触发和字段权限；科学判断受控；测试还核对 Danus/Pharos/STORM 不再注册本轮新增的通用读取代理，而原文阅读、版本定位及不可用缺口仍是明确流程要求。这不代替执行端实际原生能力的验证。第一轮现有测试也改为符合新的独立输入边界，没有把弱化旧断言当作修复。

对未修改的科学方法再次逐项核对：Virtual Lab 的 N=0、N>0、个人批评修订、独立重复、最终总结合并；SciAgents 原非自动化 research_generation 的12阶段、七次扩展不互相反馈以及末两阶段同输入；Aletheia 论文 §2 与图1 的 correct/minor fixes/critically flawed 分支及公开源码保真范围，均与现有配置对应。Aletheia 图1出处为 [arXiv 2602.10177v3](https://arxiv.org/html/2602.10177v3#S2)，内部 Deep Think 编排未公开，不能宣称复刻。

最后复查按六个维度进行：原科学指令、逐阶段实际输入、可调用工具/资料、权限与独立性、错误/修订/撤销、停止与恢复。已核对的来源与对应实现都在本表和测试中；后续只把必要平台差异保留为限制，不再将可修正的科学流程遗漏归入“实现差异”。原源码、原提示词、许可及来源哈希全部保持。


收束复查继续覆盖字段级信息边界：不把外部认证 report 当成普通元数据暴露给无关核验；STORM 来源的科学内容和书目信息都通过本次 evidence_text 给出，库外只留身份等最小元数据。原文和实际默认参数另有校验，没有将“原文件保存着”当成运行期使用证据。对架构必然不同的调度/缓存、可配置模型、闭源内部编排及 Pharos 通用计算环境仍明确保留差异；不声称随机模型输出、调用量或科研成绩相同。




## 用户补充约束：复用执行端通用能力

本轮曾接入已有 read_arxiv 到 Danus/Pharos，并新建 wikipedia_outline 给 STORM，合计涉及两种工具。用户指出执行端已经提供通用下载和阅读功能后，这两项新增接入已撤回，新增 pypdf 依赖声明与对既有 Aletheia 读取器的 PDF 扩展也一并撤回。Aletheia 原本存在的 HTML 读取器恢复到本轮之前的实现，没有把它说成本次新增。

科研流程仍要求取得实际论文/页面，核对版本、定义、条件与证明；通过执行端实际开放的原生浏览、下载及文件阅读完成。不能仅因方案工具列表里没有读取器，就断言执行端不具备阅读能力。某执行端若未开放或发生读取错误，明确记录缺口，而不在每份科研方案中重建一套通用工具。

本轮保留的改动集中在状态、权限、实际科研输入、角色交接和原默认条件。没有新增科研工具类型；原有专用检索/有界计算声明沿用。


最终交付验收：独立源码快照完整回归 **563 项全部通过，0 跳过**；七套独立 wheel 模板复验通过，514份未替换模板文件逐字匹配。三个 wheel 均不含编译缓存。本次修改涉及的1101份配置/相关核心代码/测试与工作区逐字一致；其它会话的界面或网络编辑不冒充已冻结。只读自身 ID 的具体分配查询、14项二次行为场景及前提状态双节点确认均已复核。用户补充后新增的下载/读取工具接入已撤回，通用操作复用执行端能力。最后复查未再发现新的可修正科研流程差异，必要的平台差异和模型责任仍明确保留。完整证据见 verification.md、verification-results.json、install-verification.json 与 fidelity-source-verification.json。

## 协作模板与留言板复核

2026-11-27 复核了配置目录登记的 11 套方案。下表列出工作台中实际承接职责的材料。三套团队模板每个执行角色的本轮提示都包含项目原题和本岗位方法，按岗位准入访问归档原文。由工作台派工的角色采用当前状态工具，固定版本的原文件、许可与哈希另行保存。

| 模板与对照 | 核对后的行为 | 留言板 |
| --- | --- | --- |
| 大型程序开发 · [MetaGPT 默认团队](https://github.com/FoundationAgents/MetaGPT/blob/11cdf466d042aece04fc6cfd13b28e1a70341b1f/metagpt/software_company.py) | 区分问答、PRD、设计、分析与工程交付。工程师依据实际基线、接口和增量要求开发；集成人员提供可复验的合并与检查。 | 同一跨模块接口或缺陷共用首帖；受影响岗位带着实际文件或测试版本回复。单项文件任务可直接交付。 |
| 短片制作 · [ViMax 工作流程](https://github.com/HKUDS/ViMax/blob/fd4b72e7731be6e5f88486206d25ea59849b0285/prompts/workflow.md) | 区分创意、成稿与小说路线。支持文字规划结束，也支持人物参考、父机位、候选画面对比、首尾帧与合成；可保留原声或指定全片配乐。 | 同一场次的连续性争议和返工沿用主题。脚本、镜头版本和成片由各自材料保存。 |
| 舆情分析 · [BettaFish 三路协调](https://github.com/666ghj/BettaFish/blob/b67928ff1ce515dd7672408221fb1e9500d0972d/ForumEngine/monitor.py) | 三路独立分段检索与反思，各自提交报告；编辑选择原模板，核对章节、证据和局限，输出可编辑报告及按需导出件。 | 同题并行发布段落初稿、补证修订，每五条研究发言归纳；报告引用具体帖子，恢复时可核对已处理的批次。 |
| 通用研究 · 工作台原生 | 协调岗位读取实际题面、有效任务及已提交研究进展；当前阶段模板在主节点默认启用该岗位；正式审核意见与任务完成由审核角色提交。 | 同一任务关联同一主题，独立问题可开新题。审核者可在已有开放主题澄清。 |
| Pharos | 主控根据研究者最新轮报、历史路线及检查点决定后续分工。 | 同一实例跨轮延续自己的主题，其他研究者不能读取其报告。 |
| Xean | 原问题、支持前提与独立核验材料按角色隔离，反馈记录对应某次提案尝试。 | 同一提案的驳回、补证和追加说明共用主题；重新提交另有提案引用。 |
| Danus | 主控、研究者、核验者通过事实提案、验证反馈和共享记忆交接。 | 正式审查保留结构化报告。 |
| Virtual Lab | 保留通用团队/个人会议的发言次序、批评修订、独立重复和最终总结合并。 | 发言按会议与任务选材，维持不同重复间的输入隔离。 |
| STORM | 多视角分别访谈、检索并形成有引文的文章，相同初始正文分别用于导语与润色。 | 各视角从自己的任务接收授权上下文。 |
| SciAgents | 路径、初始假说和各阶段产物有明确引用，七次扩展读取同一初始假说。 | 保留分阶段输入和结果。 |
| Aletheia | 公开材料支持生成、独立核验、小修或重启以及次数上限。 | 核验通过绑定材料交接。未公布的内部系统提示不可核对。 |

**程序与角色的分工。** 写入时校验引用可见性、任务回帖范围、五个不同研究帖的分类、同主题及原作者岗位、代码检查退出码和文件版本。原题究竟只要求文档还是完整软件、同题发言是否已由主持人处理过、证据是否支撑结论与结果是否合格，由对应角色判断。上游的专有执行环境、数据采集部署、模型权重和供应商配额须由节点准备。BettaFish 的平台数据入口使用共享的 QueryResult 导出；工作台成果支持 Markdown、HTML 与 PDF，原仪表板交互组件采用当前材料页呈现。ViMax 的小说分块与上下文选取通过任务和文件完成。留存公开提示并不保证不同模型给出相同作品或结论。

**验证路径。** test_team_fidelity 检查实际轮次的提示、限定的原文读取、按主题交接、五帖归纳、文档/成片的不同结束条件、受权的外部检索及文件导出。test_board_permissions、test_factgraph_profiles、test_xean_profile_invariants 与其它科研案例测试覆盖跨题拒绝、历史记录、盲审、独立重复、失败修订与完成信号。影像测试真实合成有声片段、静帧与竖幅 MP4 并解码音频；外部生成接口以受控服务回执验证请求和真实图片数据。工作台浏览器验收在隔离项目内完成。

新建项目可直接选择更新后的模板。已有课题保存其采用时的方案版本；有状态字段差异时，在同一工作台项目另行采用新版智能体方案，保留原方案及其记录。普通提示词与权限更新沿用共同配置发布规则。

**本次实测结果。** 全量 1,276 项回归及 36 项前端测试通过。两个安装包中的 764 份模板文件与案例逐字比对，随后从包内资源分别创建 11 个隔离项目。桌面和手机尺寸下均能由主持帖的依据链接打开调查原帖。另在本机加载 BettaFish 使用的公开五级情绪模型，对三条自拟文本执行推理，得到正面、负面、中性三项结果。该检查验证模型加载、实际推理及逐条概率输出；调查结论仍取决于真实样本和人工核验。[模型验收版本](https://huggingface.co/tabularisai/multilingual-sentiment-analysis/tree/eea032081f8d247b4303ef3565e7cec1b6f201c9)
