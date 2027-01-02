# 科研智能体：原生状态优先的配置

当前版本 v0.21.0。参考案例的科研状态和工作交接都由本框架的文件、材料、角色、任务与提示词表达，运行扩展全部为空。适配目标是保留科研方法，让用户通过简单配置修改项目；上游的状态系统、消息实现与网页展示不随方法一起移植。

未来新增案例先遵守 [适配规范](profile-adaptation.md) 与根目录 AGENTS.md。原生能力能完成的部分直接配置；真实外部检索、计算等确实不能由现有配置执行的操作，才提供普通工具。原文、许可和固定版本来源继续保存。

## 1. 对应的上游版本

| 配置 | 上游 | 固定版本 | 实际接入的研究主线 |
| --- | --- | --- | --- |
| `danus` | [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c) | `codex` 分支，`6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c` | 主控、并行研究者、冷启动审查、事实图与共享记忆 |
| `xean` | [chaoxu/xean](https://github.com/chaoxu/xean/tree/26669ebb071f8fc13e8a51f66a474d7ce9af387a) | v4.5.0，`26669ebb071f8fc13e8a51f66a474d7ce9af387a` | 探索、协调、四类检查，以及提取命题／盲证明／重构比较 |
| `pharos` | [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445) | `main` 分支，`aa0b72e4a7211311a3156ef7d993cd3be9f57445` | 任务化事实图研究主线，保留路线板、辅助任务、逐轮报告与九节检查点 |
| `virtual_lab` | [zou-group/virtual-lab](https://github.com/zou-group/virtual-lab/tree/8a3a4fd9ccc0cd297bd523751e03bc9527c91832) | `8a3a4fd9ccc0cd297bd523751e03bc9527c91832` | 科学家团队会议、专家与批评者、独立重复、合并总结 |
| `storm` | [stanford-oval/storm](https://github.com/stanford-oval/storm/tree/fb951af7744dab086e34962e9bc6fe878e145f83) | `fb951af7744dab086e34962e9bc6fe878e145f83` | 多视角访谈检索、提纲、带引文分节写作与润色 |
| `sciagents` | [lamm-mit/SciAgentsDiscovery](https://github.com/lamm-mit/SciAgentsDiscovery/tree/c5c30451b29cba813a11b5ce078909a214dad9f2) | `c5c30451b29cba813a11b5ce078909a214dad9f2` | 知识图谱路径、假说、逐字段扩展、批评与实验建议 |
| `aletheia` | [google-deepmind/superhuman](https://github.com/google-deepmind/superhuman/tree/9b620a92886b3a7655b30ddcfe36e725e9596509/aletheia) | `9b620a92886b3a7655b30ddcfe36e725e9596509` | 生成、独立验证、局部修订或重新求解 |

Aletheia 的题面材料采用 CC BY 4.0，上游软件采用 Apache-2.0。按固定提交制作配置，避免把不同历史版本的提示词、工具协议和工作方式混在一起。Danus/Pharos/SciAgents 的 Apache-2.0 许可，以及 Xean/Virtual Lab/STORM 的 MIT 许可和出处均随原文保存。

此外，内置团队模板 `software_team`、`film_crew`、`public_opinion` 分别对照 MetaGPT、ViMax 与 BettaFish 的公开版本，`paper-simplification` 与 `paper-handoffs` 为数学论文逐节简化与独立审核场景。上述科研模板（含 `pharos-simple`）与这 5 个团队/论文模板共 13 个模板均采用顶层 `tasks:` 任务协作模型，不包含旧材料触发器或系统 `goal` 阶段；团队模板的职责和工具见「工作台团队模板」，论文模板见「论文简化模板」。

## 2. 如何开始

在项目根目录安装：

```bash
python scripts/bootstrap.py
```

选择一条命令，以账户实际可调用的模型 ID 初始化独立项目：

```bash
.venv/bin/cordate init workspace/danus --template danus
.venv/bin/cordate init workspace/xean --template xean --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/pharos --template pharos
.venv/bin/cordate init workspace/pharos-simple --template pharos-simple
.venv/bin/cordate init workspace/virtual-lab --template virtual_lab
.venv/bin/cordate init workspace/storm --template storm --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/sciagents --template sciagents
.venv/bin/cordate init workspace/aletheia --template aletheia --model YOUR_MODEL_ID
```

表中使用逻辑配置路径。新课题在网页中直接编辑；用本地编辑器时将差异保存在 `课题/config/<逻辑路径>`。共享方案目录及原文归档无需复制。

Windows 将 `.venv/bin/cordate` 改为 `.venv\Scripts\cordate.exe`。Pharos 和 `pharos-simple` 默认选择 Codex App Server，其余参考案例通常使用 Pi。按 [执行端文档](executors.md) 配置支持的认证。

### 方案运行默认值与上游依据

| 方案 | 工作台加载时的选择 | 固定版本的依据 |
| --- | --- | --- |
| Pharos、`pharos-simple` | Codex App Server，`gpt-6.2-astra`，共享思考档位 `max`。主控 1 个，单独使用 `ultra`。worker 按上游初始化编制分为 3 个 `xhigh` 和 4 个 `max`。审核和辅助默认继承共享档位，helper 并发上限为 2，审核按 `review_*`/`recheck` 任务并行。 | [配置说明](../examples/pharos/assets/upstream/pharos/docs/configuration.md) · [项目初始化源码](../examples/pharos/assets/upstream/pharos/pharos/execution/scaffold.py) |
| Virtual Lab | Pi 的模型标识为 `openai/gpt-5.2`。思考程度沿用执行端默认。 | [默认模型常量](../examples/virtual_lab/assets/upstream/src/virtual_lab/constants.py) · [角色初始化](../examples/virtual_lab/assets/upstream/src/virtual_lab/prompts.py) |
| SciAgents | Pi 的模型标识为 `openai/gpt-4o`。上游不同角色的温度参数独立于思考程度。 | [上游角色模型配置](../examples/sciagents/assets/upstream/ScienceDiscovery/llm_config.py) |
| Danus | Pi 默认使用 `gpt-6.2-astra`。审核器通过 Codex 独立绑定同一型号。 | [Danus 审核启动器](../examples/danus/assets/upstream/danus/danus/verify/launcher.py) |
| Xean | 课题级模型待选。上游示例为各角色逐项填写模型和档位。 | [Xean 配置校验](../examples/xean/assets/upstream/src/policy/settings.ts) · [Xean 示例](../examples/xean/assets/upstream/examples/settings.json) |
| STORM、Aletheia | 课题级模型待选。STORM 分别配置访谈、提纲和写作模型；Aletheia 的归档资料未给出可直接用于本机执行端的统一型号。 | [STORM 初始化源码](../examples/storm/assets/upstream/knowledge_storm/storm_wiki/engine.py) · [Aletheia 归档说明](../examples/aletheia/assets/upstream/README.md) |

这些型号用于初始化新课题。执行前由节点核对本机账号的型号、档位和能力。可在工作台网页或加载科研工作台插件的会话中调整。[方案运行默认值](configuration.md#方案运行默认值)


各案例只在 `deployment.defaults.model` 写一次公共模型，实例组仅保留职责、数量和实际差异。文件名、常规新会话与持续循环等不重复声明。原角色权限、字段说明、模型名单、科研职责和隔离规则保留；任务模板的任务类型、输入/结果合同、阶段与派发写在 `agents.yaml` 的 `tasks:`，旧模板的 `task_completion` 不再出现于任务模板角色中。简化约定见 [配置入门](configuration.md)。

| 配置项 | 编辑位置 |
| --- | --- |
| Danus/Pharos/pharos-simple 研究问题和操作偏好 | `project.yaml`、`assets/project/OPERATOR.md` |
| Xean 研究问题、完成条件和初始已知条件 | `project.yaml` |
| Virtual Lab 专家身份、会议议程、轮数及依赖总结 | `assets/lab.json` |
| STORM 主题、视角、检索设置及真实文献 | `project.yaml`、`assets/research.json`、`assets/corpus.json` |
| SciAgents 图谱、来源与选定研究路径 | `assets/graph.json` |
| Aletheia 题面与候选数上限 | `project.yaml`、`assets/limits.json` |
| 任务类型、合同、阶段、派发与优先级（任务模板） | `agents.yaml` 的 `tasks`；编译生成共享 `tasks` 材料 |
| 旧模板的触发来源、条件和全网目标数量 | `agents.yaml` 的 `triggers`（已迁移任务模板不使用） |
| 公共模型和执行端 | `agents.yaml` 的 `deployment.defaults`；唯一执行端可自动选用 |
| 各组常驻数量/本机承接容量、执行差异和限额 | `agents.yaml` 的 `deployment.instance_groups` |
| 角色权限、执行方式与主节点限制；旧模板的结束条件 | `characters/*.yaml`（任务模板无 `task_completion`） |
| 科研数据结构和字段解释 | `states/*.yaml` |
| 研究和审核方法 | 当前角色引用的 `prompts/*.md`、`assets/native/` 或其它必需资产 |
| 确需自定义的工具与实现 | `tools/*.md`、`tools/scripts/`，依赖随配置保存 |

先验证，再打开工作台：

```bash
.venv/bin/cordate validate workspace/danus
.venv/bin/cordate doctor workspace/danus
.venv/bin/cordate run workspace/danus --no-auto-drive
```

检查后结束该进程，以 `run workspace/danus` 启动自动执行。工作台凭证在项目的 `.cordate/operator.token`。其它案例替换目录即可。`--no-auto-drive` 不派发模型请求；原生配置的研究角色在实际运行时按提示词创建研究记录，不会启动隐藏的专用数据初始化器。

默认模型名和示例课题不表示账户权限或真实科研成果。案例未设置硬 token／执行时间限额；填入有限硬限额后会检查执行端是否具备相应能力。Virtual Lab、STORM、SciAgents 的角色按提示词把本次议程、主题或图谱保存为研究依据。已有任务不得因输入文件热编辑而悄悄改变含义；无关新课题应另建项目。

Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、`software_team`、`film_crew`、`public_opinion`、`paper-simplification` 与 `paper-handoffs` 均使用顶层 [任务协作系统](task-center.md)：`tasks` 是唯一协作对象，任务类型、输入/结果合同、阶段、派发方式与优先级由 `agents.yaml` 的 `tasks:` 编译生成，运行器按 `assigned`/`dedicated`/`claimed` 调度；不需要材料触发器、`task_completion` 或任务树，项目完成由 `project.completion` 的 `where` 条件（无 `goal`）判定。核心 `research`/`api`、`review-and-finalize` 等未迁移模板仍使用 [通用触发](triggers.md) 和材料内提案：来源记录进入条件时登记一次发生项，`roles` 表示本次全网所需角色数量；本机 `max_concurrent` 只是承接容量，任务完成条件放在 `task_completion`，记录范围统一使用 `bound_record`；`blank` 保持最小空白起点。

## 3. 原始材料与运行提示词

| 配置 | 原文与来源清单 | 当前运行方式 |
| --- | --- | --- |
| Danus | `assets/upstream/danus/`、`assets/upstream/manifest.json`；原角色提示词也保留 | 新 `native_*.md` 与必要科研规则资产，直接调用状态接口 |
| Pharos | `assets/upstream/pharos/`、`assets/upstream/manifest.json` | 原科研角色和论证要求适配为原生任务审核、路线、辅助任务和逐轮报告；无 proposal/review_feedback 材料 |
| Xean | `assets/upstream/`、`assets/provenance.json`；原 TypeScript 和展开文本保留 | 新 `native_*.md`，用共享 `tasks`（5 类任务）组织探索、三类检查与 `blind_review` 三阶段 |
| Virtual Lab | `assets/upstream/`、`assets/provenance.json` | 原身份和科学讨论规则保留；native 提示词通过绑定任务读取当前会议输入 |
| STORM | `assets/upstream/`、`assets/provenance.json` | 原 Signature 归档；11 类科学任务、证据和引用操作适配为原生状态 |
| SciAgents | `assets/upstream/`、`assets/provenance.json` | 六组原模板归档；6 类任务承载十二科学阶段，角色按绑定任务读写材料 |
| Aletheia | `assets/upstream/prompts/`、`assets/provenance.json` | 公开题面按字节摘录，三角色系统指令依据论文适配；3 类任务组织生成、修订与验证 |

来源清单记录仓库、固定提交、源路径、本地路径和 SHA-256。归档材料保持原始字节；改编后的运行提示词有明确标识，不冒称逐字原文。归档的 Python、TypeScript 或 notebook 不会自动执行。

原文保存与运行实现相区分：这些原生案例保留科研方法，没有复刻上游内容 ID、专属检索函数、守护进程或调度器。原始项目工作副本可由用户编辑；来源校验用于追溯初始模板，不会强行恢复用户的问题。

## 4. 各配置的科研主线

### Danus

Danus 现采用**任务协作模型**：`tasks` 是唯一协作对象，状态材料只做数据/沟通；没有材料触发器、watchers、系统 `goal` 阶段对象或任务树。`tasks` 材料由 `agents.yaml` 顶层 `tasks:` 编译生成，包含 `research`（worker，assigned/池化，P2，可抢占）、`helper`（helper，dedicated，P2）、`review_fact` / `review_definition` / `recheck`（verifier，dedicated，P1）。任务具有阶段、优先级、可抢占性、`stage_results`、`outcome` 与证据/输出合同；`task.reply` 只提交任务阶段结果，不写业务材料。

保留 7 个状态材料：`tasks`、`facts`、`glossary`、`global_memory`、`sources`、`project_status`、`user_messages`。`facts` 只存已验证事实（`initial_status: verified`，无 proposal，至少 `verified`/`needs_review`），`glossary` 只存 accepted 定义（无 proposal/pending/rejected），worker/main/helper 对二者只读，只有 verifier 在独立审核通过后通过通用 `state.append` 写 facts/glossary。审核报告、辅助报告、复查报告都是对应任务记录的结果（`domain.stage_results` / `domain.outcome`），不再有 `review_feedback`、`helper_results`、`recheck_reports` 材料。原先的 `assignments`、`helper_tasks`、`recheck_tasks`、`local_memory`、`goal` 均已删除；个人草稿使用实例私有 workspace 文件。

worker 保持常驻自主循环：有绑定任务先做，`task.reply` 后继续；未绑定时用 `task.available`/`task.claim` 领取 `research` 任务，无任务时自选最有力方向研究。完整候选通过 `task.delegate(rule="review_fact")` 提交；不调用 `state.propose`、不写 facts；不通过时读任务报告并新建平级审核任务，不做同 ID `proposal_revision` 重提。verifier 冷启动，只读绑定任务与正式 facts/glossary/sources，不读题面/OPERATOR/用户消息/global_memory/其他任务；通过时先写事实与词表，再 `task.reply(accepted, output=完整报告, evidence_refs=[实际写入记录])`。main 内部维护目标/路线（续接会话 + 私有 workspace），不写 facts/glossary，只通过 `project_status` 的 completion 记录结项（引用覆盖原题的 active/verified facts）。

Danus 主控必读项目种子，全部角色必读通用词表；种子定义经 `review_definition` 任务审核，不由 main 直接写 glossary。审核角色绑定共同模型政策，在模型科研调用之前完成能力和所选模型/来源预检并取得共同执行授权；详见 [执行准入](execution-admission.md)。名单并不证明数学论证正确；任务/状态层检查身份、权限、任务绑定、直接引用条件、输出合同和 evidence 已写入，数学正确性、防自审与依赖闭包仍由角色规则负责。

主控不能以自己提交新数学事实代替研究者。证明必须自包含，保持原文本数学约束、前提检查和冷启动审查方法。原 `gm_*`、`fact_submit`、内容寻址 ID 和 BM25 数据接口不再复制；检索使用状态筛选和图关系，专用状态包装脚本与 `fact_gate` 已移除。

Danus 采用上游的默认 worker 编制，3 个常驻 worker 使用 `high`，4 个使用 `xhigh`。创建预览按组展示数量和档位，主控、辅助和审核角色单独计数。[上游操作指南](../examples/danus/assets/upstream/danus/docs/operating-guide.md)

Danus 与 Pharos 的上游审核服务都为每份有效请求启动独立审核。Danus、Pharos 与 `pharos-simple` 的 verifier 为每个 `review_fact`/`review_definition`/`recheck` 任务冷启动独立实例并允许并行；实际并发仍受执行端、资源和项目预算约束。[Danus 审核入口](https://github.com/frenzymath/Danus/blob/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c/danus/verify/service.py#L44) · [Pharos 审核入口](https://github.com/frenzymath/Pharos/blob/aa0b72e4a7211311a3156ef7d993cd3be9f57445/pharos/verify/service.py#L41)

Danus 的主控只能由当前项目主节点执行。研究者和审核者都可以在其它成员节点运行；单次审核由任务派发、绑定和节点执行容量决定。

撤销使用原生 `state.invalidate`/`set_status(needs_review)`，由 `recheck` 任务中的 verifier 检查后继依赖并记录实际处置；后续新证明走新的 `review_fact`。没有自动级联撤销程序，也没有把模型审核变成确定性数学证明器。详见 [Danus README](../examples/danus/README.md)。

### Pharos

Pharos 现已迁移到与 Danus 相同的**任务协作模型**：材料从 19 个压到 12 个，4 条材料触发器全部移除，无系统 `goal` 阶段。`tasks` 统一承载 `research`、`helper`、`review_fact`、`review_definition`、`recheck`；`facts` 只存 active/verified 正式事实，`glossary` 只存 accepted 定义，审核/复查/辅助报告保存在任务 `stage_results`。main/worker/helper 对 facts/glossary 只读，只有 verifier 在独立审核通过后用通用 `state.append` 写入；worker 不再使用 `state.propose`。

保留的领域材料是 `route_board`、`checkpoints`、`expert_guidance`、`computations`、`worker_reports`、`global_memory`、`sources`、`project_status`、`user_messages` 与事实/词表。helper 由 `helper` 任务以 dedicated 实例承接，报告保持 `unverified`；main 通过 `research` 任务分配常驻 worker，并在改派前读取最新 `worker_reports`；worker 只读自己的报告、绑定任务及许可材料，不读路线板或检查点。粗略草稿保存在实例私有 workspace，不再有 `local_memory` 材料。

运行提示词保留原科学段落：先查文献、直接证明与失败诊断、反例检查、路线评价、九节检查点、专家原话/摘要和禁用出处。`custom.polynomial_probe` 只开放给 worker 做有界精确有理多项式运算并把输入/结果/局限写入 `computations`；worker 可提交的 `definitions` 在事实通过后由 verifier 回流 `glossary`，对应上游 `_merge_glossary`。verifier 与 helper 不执行计算；没有移植上游数据库、时钟服务、进程管理和论文排版流水线。详见 [Pharos README](../examples/pharos/README.md)。

`pharos-simple` 是可独立选择的 Pharos 派生模板，材料 13 个：复用上述任务底座并增加 `conjectures` 猜想留言板，把原 `conjecture_tasks` 合并为 `conjecture_propose`、`conjecture_check`、`conjecture_refute`、`conjecture_prove`、`conjecture_subordinate`、`conjecture_review` 六种任务。10 个角色全部保留；数值/猜想岗位用绑定 `task.reply` 交回主题、回复和计算，`conjecture_prove`/`conjecture_refute` 以带 `conjecture` 与 `verdict` 的 `review_fact` 任务送审，只有 verifier 能写事实并把首帖改为「已证明」/「已否定」。[模板说明](../examples/pharos-simple/README.md)

### Xean

Xean 采用**任务协作模型**，没有 `goal` 阶段、材料触发器或系统任务树。保留 11 个材料：`tasks`、`notes`、`facts`、`proposals`、`checks`、`proofs`、`filings`、`review_feedback`、`campaign`、`search_runs`、`user_messages`。原 `goal`、`exploration_tasks`、`proof_tasks`、`review_tasks` 已删除；`proposals` 与 `review_feedback` 保留为普通领域列表/留言板，不启用 proposal 审批工作流，也不使用 `state.propose`。

`agents.yaml` 的 `tasks:` 定义 5 类任务，全部为 `dedicated`、P2、`preemptible: false`、`create_roles: [coordinator]`：`exploration`（explorer）、`review_source`（source）、`review_correctness`（correctness）、`review_requirements`（requirements）与 `blind_review`（statement）。四类检查仍为来源、正确性、完成要求和独立重构；“命题提取 → 盲证明 → 重构比较”由同一个 `blind_review` 任务的三个阶段实现：

| 阶段 | 承办角色 | 结果合同 | outcome 与去向 | 读取边界 |
| --- | --- | --- | --- | --- |
| `statement` | `statement` | 必填 `targets`、`premises` | `ready → proof`，要求实际写入证据 | 读取绑定任务的完整核验包 |
| `proof` | `proof` | 必填 `joint_proof`、`proof_ref` | `proved → reconstruction`，要求实际写入证据 | 字段 ACL 隐藏笔记、摘要、支持闭包、candidate 与检查报告，只保留 `problem`、`completion_criteria` 与 `stage_results` |
| `reconstruction` | `reconstruction` | 无阶段结果字段 | `done → complete`，要求实际写入证据 | 读取完整 `domain.input` 与 `statement`/`proof` 阶段结果 |

explorer 写研究笔记（`notes` graph）并新增普通 `proposals` 记录；coordinator 建立索引、用 `task.delegate` 创建检查任务，核验检查记录的可信 `author.role_id`、任务引用、同一候选尝试及有效前提后，才向 `facts` 写入带 `proposal_ref` 的成果。来源、正确性、要求和重构的判定规则写在各审核提示词中；`CORRECT_STATEMENT` 后由协调者创建新的 `blind_review` 任务，旧 READY 或修正报告不能替代 PASS。证明与盲证输入由任务阶段结果和字段权限推进，普通 `state.get/query` 不能绕过这层隔离；各一次性角色只能通过 `task.reply` 提交绑定任务的阶段结论。

结项条件为 `search_runs` 的 `status: finished`、`record_state: active`、写入角色 `coordinator`；`finished` 的证据须引用 `campaign.accepted`，或在最后一轮核验处理完后引用已完成的 `exploration` 任务并写明轮次耗尽。

原来复制的 `xean.py`、`xean_policy.py`、`read_notes/submit_*` 包装工具和隐藏 policy 角色已删除；无需 `ends_round` 工具。现在的科学接受条件由协调角色按提示词判断，框架强制普通权限、任务绑定、任务输入/结果合同、有效引用、状态转换和执行授权。候选与科学结果对应不由通用引用检查自动证明。协调者及相关检查角色已绑定执行前模型政策。不能将它描述为与原确定性 Python/TypeScript 接受器等价。原数字轮数控制和专用恢复命令也不再是本配置的运行机制。详见 [Xean README](../examples/xean/README.md)。

### Virtual Lab

Virtual Lab 已迁移到任务协作模型，保留团队会议和个人会议：团队由 PI 开场、专家依次讨论、PI 综合和总结；个人会议由专家回答、Scientific Critic 批评、专家修订；可独立重复，再只使用各次最终总结合并。

最终保留 8 个材料：`tasks`、`meetings`、`turns`、`sources`、`retrievals`、`summaries`、`lab_status`、`user_messages`；原 `goal` 与 `turn_tasks` 已删除，不再有材料触发器或 `task_completion`。`tasks:` 定义 4 类发言任务（`principal_investigator_turn`、`scientific_critic_turn`、`statistician_turn`、`signal_scientist_turn`），均为 `dedicated`、P2，由 coordinator 通过 `task.delegate` 创建、用 `task.cancel` 替换未终态任务。

发言任务的输入携带本轮议程、问题、规则、获准上下文、`meeting_ref` 与 `context_refs`；参与科学家只看到绑定任务的允许字段，`meeting_ref`/`context_refs` 对发言者隐藏。结果合同必填 `turn`（指向 `turns` 中 active 的记录），`done` 要求非空证据引用；科学家先 `state.append` 保存发言与检索证据，再用 `task.reply` 交回。coordinator 按可信作者、任务类型和 `turn_index` 核验后推进下一项，并在所有议程有有效总结后写 `lab_status`（`domain.outcome: completed`、`domain.record_state: active`）。项目完成条件为 `lab_status` 的 `domain.outcome: completed`、`record_state: active`，写入角色 `coordinator`。

会议计划、发言任务、实际发言、总结引用和完成信号全部是原生状态；没有 Python 会议调度器、消息组装器或终局输出收割器。仅保留可选 PubMed Central（PMC）HTTP 普通工具；默认议程十四次是有效科学家发言数，协调者和重试会额外调用模型。详见 [Virtual Lab README](../examples/virtual_lab/README.md)。

### STORM

STORM 已迁移到任务协作模型，保留经典方法：生成视角、逐视角访谈与检索、建立和修订提纲、分节写作、导言、去重和证据核验。原 `goal`、`work_items` 和材料触发器已删除，最终保留 8 个材料：`tasks`、`sources`、`results`、`retrievals`、`articles`、`feedback`、`campaign`、`user_messages`。

`tasks:` 定义 11 类任务，依研究顺序为 `related_topics`、`perspectives`、`interviewer`、`interviewer_plain`、`query_writer`、`expert`、`outline_drafter`、`outline_refiner`、`section_writer`、`lead_writer`、`polisher`；均为 `dedicated`、P2，由 coordinator 创建。输入字段保持 `instruction`、`topic`、`perspective`、`turn`、`input_text`、`evidence_text`、`input_refs`、`source_refs`，其中 `input_refs` 不进入科学角色的字段投影。结果合同必填 `summary`、可选 `result_refs`；`done` 要求 `require_evidence: true` 与 `evidence_must_be_written: true`，`blocked` 要求 `require_reason: true`。

各科学角色只读取绑定任务投影、共有来源库和自己的输出，不开放其它实例的结果正文；必要前序材料由协调者显式写入 `input_text`。文献选择、摘录、来源关联和引用整理由角色配置完成；每个稿件记录 `source_refs` 的有序引用，最终 `reference_refs` 仍指向实际来源；正文 `[1]` 等是显示约定。结项条件为 `campaign` 的 `status: completed`、`record_state: active`，写入角色 `coordinator`。

保留已有的可选 SearXNG 检索脚本；相关页面的通用浏览和目录读取复用执行端能力，不重复封装。提供的离线文献由角色读资产并写入 `sources`，再用状态查询与科研判断选取；不再运行 BM25、MiniLM、向量缓存或隐藏排序控制器。无证据和检索服务失败使用不同状态；没有证据不能宣称形成有来源支持的报告。详见 [STORM README](../examples/storm/README.md)。

### Aletheia

Aletheia 已迁移到任务协作模型，最终保留 6 个材料：`tasks`、`problems`、`candidates`、`reviews`、`solutions`、`unresolved`；原 `goal`、`work` 与材料触发器已删除。`tasks:` 定义 3 类任务，均为 `dedicated`、P2：`generate`（generator）、`revise`（reviser）与 `verify`（verifier）。`generate`/`revise` 的结果必填 `candidate_ref`，`verify` 的结果必填 `review_ref`，其 `correct`/`minor_fixes`/`critically_flawed` 三个 outcome 均要求 `reason` 与 `evidence_refs`。

候选的 `work_ref` 现在指向 `tasks` 记录。verifier 的 `candidates` 读取权限是字段投影：`records: all`，但仅投影 `id`、`record_type`、`record_state`、`status` 等元数据；待审题面与候选正文来自绑定的 `verify` 任务输入，并非把 verifier 的读取范围缩成单个 candidate 记录。verifier 在独立会话中保存 `reviews`，用 `state.set_status` 把候选定为 `correct`/`minor_fixes`/`critically_flawed`，再用 `task.reply` 提交判决与报告引用。协调者依据判决创建 `revise` 或新的 `generate` 任务，并在尝试耗尽时归档未解决记录。

结项条件为 `problems` 的 `status: finished`、`record_state: active`，写入角色 `coordinator`；`finished` 证据须指向有效 `solutions` 或 `unresolved` 记录。详细的题面来源、运行预算与权限映射见 [Aletheia 配置](../examples/aletheia/README.md)。

### SciAgents

SciAgents 已迁移到任务协作模型，保留 non-automated 科研主线的十二个科学阶段：路径释义、七字段假说、七次逐字段扩展、批评、分子建模建议、实验建议。原 `goal`、`work_items` 与材料触发器已删除，最终保留 9 个材料：`tasks`、`knowledge_graph`、`paths`、`sources`、`results`、`hypotheses`、`research_reports`、`campaign`、`user_messages`。

`tasks:` 定义 6 类任务，均为 `dedicated`、P2：`ontologist`、`scientist`、`expander`、`critic`、`modeling`、`experimental`。输入包含 `role`、`research_input`、`stage`、`ordinal`、`path_text`、`source_summary`、`path_ref`、`input_refs`，其中 `expander` 另有 `target_field`；结果必填 `output_ref`，`done` 要求 `require_evidence: true`。`input_refs` 与 `path_ref` 仅协调者可见，不进入科学角色的字段投影。

图谱来源、节点、边、路径、任务、假说和研究结果全部存入原生材料。协调者通过通用资产读取与 `state.append` 导入 `graph.json`，用实际 `record_ref` 建关系；显式路径按输入核对，需要研究者选路时用原生图查询和角色判断，不宣称保留确定性 BFS 最短路程序。七字段假说使用 `states/hypotheses.yaml` 的必需字段；七次扩展分别读取同一原假说及其目标字段，建模和实验建议读取同一份已批评草案，实验角色不读取建模回答。结项条件为 `campaign` 的 `domain.outcome: protocol_complete`、`record_state: active`，写入角色 `coordinator`。

没有图导入脚本、阶段调度器、JSON 提取器、报告拼装器或专用运行工具。没有外部新颖性验证，结果仍明确 `unverified`。详见 [SciAgents README](../examples/sciagents/README.md)。

### 论文简化模板

`paper-simplification` 与 `paper-handoffs` 均使用顶层 `tasks:`，没有材料触发器、`workflow` 或系统 `goal` 阶段，最终都只保留 2 个材料：`tasks` 与 `manuscript`。两者都由新增的常驻 `coordinator` 在 active 稿件尚无未终态任务时用 `task.delegate` 开单，角色包括 `coordinator`、`simplifier`、`reviewer`；`searxng_search` 与 `read_arxiv` 只承担外部文献访问。

- **`paper-simplification`**：单一任务类型 `paper_simplification`，在同一任务内包含 `simplify` 与 `review` 两个阶段。简化员运行三步 Flow 逐节改写，`state.update` 原地保存工作稿，完成后以 `state.replace` 生成新清稿并提交 `manuscript` 与 `completion_note`；`simplify` 阶段 outcome 为 `submitted`（进入 `review`）与 `blocked`。审核员只读稿件元数据与 `domain.text`，不能读 `brief`/`notes`，也不能改稿；`review` 阶段 outcome 为 `accepted`（完成）、`revise`（回到 `simplify`）与 `author_input`。项目完成条件为 `tasks` 满足 `domain.kind: paper_simplification`、`domain.outcome: accepted`、`status: completed`、`record_state: active`，写入角色 `reviewer`。
- **`paper-handoffs`**：两个独立任务类型 `simplify_manuscript`（simplifier，P2）与 `review_manuscript`（reviewer，P1），两者输入中的 `manuscript` 都设 `pin: true` 钉住创建时的稿件版本。简化员完成后创建 `review_manuscript` 任务并 `task.reply`；审核员 `revise` 时创建新的 `simplify_manuscript` 任务，`accepted` 完成项目，`author_input` 结束任务等待作者更新。项目完成条件为 `tasks` 满足 `domain.kind: review_manuscript`、`domain.outcome: accepted`、`status: completed`、`record_state: active`，写入角色 `reviewer`。

两套模板的审核员对 `manuscript` 的读取都被限制为 `domain.text`（记录范围仍为 `all`，但字段只投影稿件状态与正文），不能读取 `brief` 与简化员 `notes`。详见 [paper-simplification README](../examples/paper-simplification/README.md) 与 [paper-handoffs README](../examples/paper-handoffs/README.md)。

## 5. 核心与配置的分工

| 能力 | 核心提供 | 配置决定 |
| --- | --- | --- |
| 科研数据 | graph/list/message board、引用、追加、状态转换、作废和同步 | 候选、报告等普通材料的字段、科学含义及依据 |
| 访问与来源 | read/write/propose，角色/实例/步骤范围取交集，bound_record，可信 author；任务协作经 `task.*` 与字段投影 | 各角色的动作、记录、字段和状态转换范围 |
| 执行 | 执行前模型/来源/能力准入、单轮、goal、flow、任务合同与派发、旧模板全网触发名额、真实退出后续轮 | 共同模型名单、`tasks` 类型与合同、旧模板触发规则、可选来源限制、角色循环、步骤和本地容量 |
| 审查 | 普通字段、真实引用、必需理由/证据、任务阶段结果与字段投影 | 候选—成果对应、防自审、审查充分性、结果登记与下一步研究方法 |
| 科研工具 | 明确入口加载、调用、参数验证及权限继承 | 必要的真实计算、检索和证据处理 |
| 材料展示 | 本项目网页、图视图、查询和导出 | 科研字段与正文；不依赖上游界面 |

`cordate-profiles` 只提供模板分发。参考案例均为零运行扩展；没有旧科研控制器的兼容实现。核心没有项目名称分支。

这些案例不再因上游 API 消息格式额外要求 separate_system_prompt、conversation_messages 或 end_on_tool；仍需执行端真正支持所选模式、工具、上下文隔离和限额。普通 MCP 连接不能代替可信执行前准入或生命周期报告。能力情况见 [执行端](executors.md) 与 [宿主](host.md)。

## 6. Worker 退出与新轮次

确认前一个 worker 已真实退出，就按配置开启下一轮。`failed`、`not_started` 或业务内容未知都不会让通用运行器自动关闭常驻实例。尚未完成的任务保持待处理，一次性角色继续遵循其循环设置和任务终态。

真实退出、业务结果和用量结算分别处理；迟到用量不二次推进循环。没有确认退出时不启动重叠 worker。项目剩余额度、显式停止、项目完成和角色配置仍决定是否继续。详见 [生命周期说明](worker-isolation-fix.md)。

## 7. 验证与更新边界

验证覆盖原文哈希、这些案例零扩展装配、真实原生工具闭环、角色/实例/任务隔离、引用有效性、缺证据与失败续轮、成果完成。原 Python 控制器的函数对照和消息字节等价不再是运行保证；归档原文的哈希仍保留。

没有调用付费模型，没有证明科研能力或最终成果与上游相同。外部定理检索需要真实服务配置；默认关闭或服务失败不意味着不存在相关文献。完整测试记录见 [验证报告](verification.md)。

修改源码案例后同步 wheel 模板：

```bash
python scripts/sync_reference_templates.py
python scripts/sync_reference_templates.py --check
python scripts/run_tests.py --report docs/verification-results.json
python -m build --wheel --outdir dist ./profiles
```

编辑入口为 examples 中的参考配置，wheel 模板是逐字镜像。旧版本项目不会自动切换 schema；请从新模板建立项目并明确导入需保留的研究记录，避免悄悄改变 ID、权限和审查证据。

科研状态完整性修补、各案例新增材料及迁移边界见 [research-state-repairs.md](research-state-repairs.md)。


二次原项目核对保留了 Xean 的探索—协调—核验交替、默认 10 个科学轮次、协调者提名与外部核验凭据（现由 `exploration`、`review_*` 任务与 `search_runs` 承载）；STORM 的原默认参数、无视角分支、通过执行端真读相关目录、每阶段输入以及导语/去重相同输入通过 `tasks` 的 11 类任务与提示词对齐。Danus/Pharos 主控续接会话，其它角色冷启动，主控偏好不注入科研判断；论文正文读取复用执行端原生能力。详情见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。

## 内置方案的留言板

| 方案 | 主题如何组织 | 角色边界 |
| --- | --- | --- |
| 通用研究（核心示例） | 任务进展以同一个 tasks 记录为主题；独立问题可由研究者直接开题。 | 研究者开题、回帖并可更正自己的帖子；协调者还可管理主题；审核者只在已有主题回帖。正式审核意见进入 `review_feedback` 列表。 |
| Pharos | 同一 worker 的首份轮报作为主题，后续每轮追加报告。主控按作者与时间读取最新报告。 | worker 仅能读自己的轮报；main 和 helper 可读，verifier 不读。轮报只追加，默认在项目网页隐藏。 |
| pharos-simple | 除 worker 轮报外，`conjectures` 留言板用首帖保存命题与条件、回帖保存检验/证明/核验讨论。 | 数值/猜想岗位按任务在指定主题回帖；只有 verifier 能改变首帖裁决状态，证据须含同主题核验回复与匹配的已核验事实。 |
| Xean | `review_feedback` 是普通留言板，驳回、补证与后续说明按同一 `proposals` 记录归组；重新提交使用新的普通 proposal 记录和独立主题。它不是 proposal 审批工作流。 | 协调者发表意见，explorer 阅读；独立审查与盲证岗位不读反馈。结案引用具体意见帖，更正另发补充说明。 |
| 大型程序开发、短片制作、舆情分析 | 使用普通 `discussion` 留言板，分别按接口或缺陷、场次或连续性问题、事件及核实问题复用首帖；任务输入的 `domain.topic` 可选绑定一个讨论首帖。 | 负责人开题管理；执行角色受 `reply_assigned` 约束，只能在所绑定任务的 `topic` 内回帖；`topic` 未填或不在本任务内的回帖被拒绝。 |

舆情主持归纳可点开五条依据，定位原调查员及原帖正文；报告编辑可引用完整归纳或具体补证。

Virtual Lab、STORM、SciAgents、Aletheia 与两个论文模板没有留言板：Virtual Lab 的发言按会议、轮次和发言任务交接，STORM 按检索、访谈和写作任务传递材料，SciAgents 用 `results`/`hypotheses`/`research_reports` 归档阶段输出，Aletheia 用 `candidates`/`reviews` 与任务结果交接，两个论文模板只使用 `tasks` 与 `manuscript`。这些结构化列表的权限投影和任务输入已承担上下文隔离；科学判断、任务状态和项目完成条件继续由各自的正式材料记录。

## 工作台团队模板

在「创建项目」选择内置配置，也可从「智能体配置库」派生自己的团队。以下三套方案已迁移到任务协作模型：负责人通过 `task.delegate` 分派 `dedicated` 任务，各岗位在绑定任务中写入领域材料并用 `task.reply` 提交摘要、理由和证据引用，支持独立任务并行、按主题讨论、产物引用、返工及最终验收；原 `goal` 阶段、`states/tasks.yaml` 与全部材料触发器已删除，项目完成由 `delivery` 的 `status: accepted`、`record_state: active` 条件判定，写入角色为 `lead`。

| 模板 | 团队如何交接 | 真实工具和环境 |
| --- | --- | --- |
| [大型程序开发](../examples/software_team/README.md) | 团队负责人用 `task.delegate` 分派 product/analyst/architect/developer/integrator 任务；架构师交接接口和基线，开发者分模块提交，集成人员合并并运行测试 | 本机 Git；构建节点预装 Docker 或 Podman，以及由 `CORDATE_BUILD_IMAGE` 指定的本地工具链镜像 |
| [短片制作](../examples/film_crew/README.md) | 导演用 `task.delegate` 分派 writer/artist/editor 任务；可交文字规划，也可继续制作参考图、镜头和成片 | 分镜绘制需要 Pillow；合成使用 FFmpeg，可用系统程序或安装 `pip install -e './profiles[film]'` 一并准备依赖。动态镜头可由节点配置的 OpenRouter 视频模型生成 |
| [舆情分析](../examples/public_opinion/README.md) | 主持人用 `task.delegate` 分派 news/media/insight/reporter 任务；三路按段落发布初稿与补证，主持人每五条研究发言归纳，编辑保存分渠道依据、主持帖与最终报告 | Tavily、博查、SearXNG 或共享资料；本地语料与可选情绪模型；HTML/PDF 排版依赖见模板说明 |

每份方案的 `assets/upstream/manifest.json` 固定上游提交、原文件与哈希，原许可证随档保存。工具的产物由角色直接引用；任务的 `input` 含必填 `goal`、可选 `inputs` 与指向 `discussion` 的 `topic`，结果必填 `summary`、可选 `refs`；`done` 要求理由和非空证据引用，`blocked` 要求理由。验收材料需要具体的审查记录和证据，团队负责人负责判断交付质量。

## 内置模板的任务模型与验收

除核心 `research`/`api`、`review-and-finalize` 与 `blank` 外，本页列出的参考模板均已迁移到顶层 `tasks:` 任务协作模型：没有系统 `goal` 阶段、材料触发器、watcher 或 `task_completion`；任务由 `task.delegate` 或受权任务命令创建、承办者用 `task.reply` 提交阶段结果与结论，runner 按 `assigned`/`dedicated`/`claimed` 调度。项目完成由 `project.completion` 的 `where` 条件（无 `goal`）判定。核心 `research`/`api` 等未迁移模板仍保留原生 `goal`、flow、材料触发与 proposal 示例；`blank` 是最小起点。

| 模板 | 任务模型与参与岗位 | 推进、退回与最终依据 |
| --- | --- | --- |
| 通用研究（核心示例） | `goal` + `flow` + proposal/trigger 示例；拆题规划 → 研究与核验（研究者、审核者）→ 全项目验收（审核者） | 常驻任务协调主控推进或退回。审核者可从全项目验收退回研究与核验，也是唯一能确认完成的智能体。先将全项目任务置为 done，再将指向该任务的提案置为 accepted，结案证据须引用该任务。 |
| Danus | `tasks`：`research`、`helper`、`review_fact`、`review_definition`、`recheck`；main 内部维护目标/路线 | main 创建/读取任务并在内部维护目标与路线；worker 以 `review_fact` 提交候选；verifier 独立审核并写入 facts/glossary；main 在 `project_status` 引用覆盖原题的有效已核验事实结项。 |
| Pharos、`pharos-simple` | `tasks`：`research`、`helper`、`review_*`、`recheck` 与（simple 的）`conjecture_*` | main 创建/管理任务，按轮报、路线和检查点决定继续、换路或验收；worker/猜想岗位以 `review_fact` 提交候选；verifier 独立审核并写 facts/glossary；main 在 `project_status` 引用覆盖原题的有效已核验事实结项。 |
| Xean | `tasks`：`exploration`、`review_source`、`review_correctness`、`review_requirements`、`blind_review`（`statement → proof → reconstruction`） | coordinator 派工、退回和结项。`search_runs.finished` 证据须为 `campaign.accepted`，或在最后一轮核验清空后引用已完成的 `exploration` 任务并写明轮次耗尽。 |
| Virtual Lab | `tasks`：4 类发言任务（PI、Scientific Critic、Statistician、Signal Scientist） | coordinator 安排各轮及独立合并，必要时 `task.cancel` 替换；参与者以 `task.reply` 交回 `turn` 引用。`lab_status`（`domain.outcome: completed`）引用有效总结，确认的是会议交付。 |
| STORM | `tasks`：11 类研究任务（视角、访谈、检索、提纲、写作、导语、润色） | coordinator 创建、推进和退回。`campaign`（`status: completed`）引用已归档文章；`done` 需要实际写入证据，`blocked` 需要理由。 |
| SciAgents | `tasks`：`ontologist`、`scientist`、`expander`、`critic`、`modeling`、`experimental` | coordinator 按阶段结果安排返工；每项任务提交 `output_ref`。`campaign`（`domain.outcome: protocol_complete`）关联正式保存的待验证报告。 |
| Aletheia | `tasks`：`generate`、`revise`、`verify` | coordinator 依据独立判决创建修订、重做或归档任务；verifier 给出 `correct`/`minor_fixes`/`critically_flawed`。`problems`（`status: finished`）附 `solutions` 或 `unresolved` 及原因。 |
| 大型程序开发 | `tasks`：product、analyst、architect、developer、integrator；需求分流 → 架构 → 开发 → 集成测试 | lead 分派、退回并检查产物。`delivery`（`status: accepted`）须引用真实报告和检查，程序交付核对通过的 `checks`。 |
| 短片制作 | `tasks`：writer、artist、editor；剧本规划 → 镜头制作 → 剪辑合成 | lead 分派、退回并验收。文字规划可由 `plans` 直接验收，成片按实际 `cuts` 版本验收；`delivery`（`status: accepted`）触发完成。 |
| 舆情分析 | `tasks`：news、media、insight、reporter；并行调查 → 报告编写 | lead 全程主持，缺证或修稿时派发新任务；`delivery`（`status: accepted`）须引用已归档的有来源 `reports`。 |
| `paper-simplification` | `tasks`：`paper_simplification`（`simplify ↔ review` 两阶段）；coordinator、simplifier、reviewer | simplifier 逐节原地改写后以 `state.replace` 产生清稿并送审；reviewer 决定 `accepted`/`revise`/`author_input`。完成条件为 `tasks` 的 `domain.kind: paper_simplification`、`domain.outcome: accepted`、`status: completed`、`record_state: active`，writer 为 reviewer。 |
| `paper-handoffs` | `tasks`：`simplify_manuscript`（P2）与 `review_manuscript`（P1，输入钉住稿件版本）；coordinator、simplifier、reviewer | simplifier 完成后创建审核任务并 `task.reply`；reviewer `revise` 时创建新简化任务，`accepted` 完成。完成条件为 `tasks` 的 `domain.kind: review_manuscript`、`domain.outcome: accepted`、`status: completed`、`record_state: active`，writer 为 reviewer。 |

项目总览对核心 `research`/`api` 等含 `goal` 的模板显示本阶段可运行的角色、可以切到的阶段和最终验收人；已迁移任务模板不显示目标阶段，改由 `tasks` 记录、阶段结果与完成信号反映进展。完成后可点开有网页读取权限的验收记录。任务合同、完成条件与证据类型由程序核对，论据的质量、原题的覆盖程度和是否需要返工由相应岗位判断。已有项目采用时保存的方案仍对应原有版本。
