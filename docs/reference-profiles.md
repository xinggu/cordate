# 科研智能体：原生状态优先的配置

当前版本 v0.21.0。参考案例的科研状态和工作交接都由本框架的文件、材料、角色、任务与提示词表达，运行扩展全部为空。适配目标是保留科研方法，让用户通过简单配置修改项目；上游的状态系统、消息实现与网页展示不随方法一起移植。

未来新增案例先遵守 [适配规范](profile-adaptation.md) 与根目录 AGENTS.md。原生能力能完成的部分直接配置；真实外部检索、计算等确实不能由现有配置执行的操作，才提供普通工具。原文、许可和固定版本来源继续保存。

## 1. 对应的上游版本

| 配置 | 上游 | 固定版本 | 实际接入的研究主线 |
| --- | --- | --- | --- |
| `danus` | [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c) | `codex` 分支，`6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c` | 主控、并行研究者、冷启动审查、事实图与共享记忆 |
| `xean` | [chaoxu/xean](https://github.com/chaoxu/xean/tree/26669ebb071f8fc13e8a51f66a474d7ce9af387a) | v4.5.0，`26669ebb071f8fc13e8a51f66a474d7ce9af387a` | 探索、协调、四类检查，以及提取命题／盲证明／重构比较 |
| `pharos` | [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445) | `main` 分支，`aa0b72e4a7211311a3156ef7d993cd3be9f57445` | 事实图研究主线，增加路线板、辅助任务、工作文件与研究汇报 |
| `virtual_lab` | [zou-group/virtual-lab](https://github.com/zou-group/virtual-lab/tree/8a3a4fd9ccc0cd297bd523751e03bc9527c91832) | `8a3a4fd9ccc0cd297bd523751e03bc9527c91832` | 科学家团队会议、专家与批评者、独立重复、合并总结 |
| `storm` | [stanford-oval/storm](https://github.com/stanford-oval/storm/tree/fb951af7744dab086e34962e9bc6fe878e145f83) | `fb951af7744dab086e34962e9bc6fe878e145f83` | 多视角访谈检索、提纲、带引文分节写作与润色 |
| `sciagents` | [lamm-mit/SciAgentsDiscovery](https://github.com/lamm-mit/SciAgentsDiscovery/tree/c5c30451b29cba813a11b5ce078909a214dad9f2) | `c5c30451b29cba813a11b5ce078909a214dad9f2` | 知识图谱路径、假说、逐字段扩展、批评与实验建议 |
| `aletheia` | [google-deepmind/superhuman](https://github.com/google-deepmind/superhuman/tree/9b620a92886b3a7655b30ddcfe36e725e9596509/aletheia) | `9b620a92886b3a7655b30ddcfe36e725e9596509` | 生成、独立验证、局部修订或重新求解 |

Aletheia 的题面材料采用 CC BY 4.0，上游软件采用 Apache-2.0。按固定提交制作配置，避免把不同历史版本的提示词、工具协议和工作方式混在一起。Danus/Pharos/SciAgents 的 Apache-2.0 许可，以及 Xean/Virtual Lab/STORM 的 MIT 许可和出处均随原文保存。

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
| Pharos、`pharos-simple` | Codex App Server，`gpt-6.2-astra`，共享思考档位 `max`。主控 1 个，单独使用 `ultra`。worker 按上游初始化编制分为 3 个 `xhigh` 和 4 个 `max`。审核和辅助默认继承共享档位，辅助触发并发上限为 2。审核按提案并行。 | [配置说明](../examples/pharos/assets/upstream/pharos/docs/configuration.md) · [项目初始化源码](../examples/pharos/assets/upstream/pharos/pharos/execution/scaffold.py) |
| Virtual Lab | Pi 的模型标识为 `openai/gpt-5.2`。思考程度沿用执行端默认。 | [默认模型常量](../examples/virtual_lab/assets/upstream/src/virtual_lab/constants.py) · [角色初始化](../examples/virtual_lab/assets/upstream/src/virtual_lab/prompts.py) |
| SciAgents | Pi 的模型标识为 `openai/gpt-4o`。上游不同角色的温度参数独立于思考程度。 | [上游角色模型配置](../examples/sciagents/assets/upstream/ScienceDiscovery/llm_config.py) |
| Danus | Pi 默认使用 `gpt-6.2-astra`。审核器通过 Codex 独立绑定同一型号。 | [Danus 审核启动器](../examples/danus/assets/upstream/danus/danus/verify/launcher.py) |
| Xean | 课题级模型待选。上游示例为各角色逐项填写模型和档位。 | [Xean 配置校验](../examples/xean/assets/upstream/src/policy/settings.ts) · [Xean 示例](../examples/xean/assets/upstream/examples/settings.json) |
| STORM、Aletheia | 课题级模型待选。STORM 分别配置访谈、提纲和写作模型；Aletheia 的归档资料未给出可直接用于本机执行端的统一型号。 | [STORM 初始化源码](../examples/storm/assets/upstream/knowledge_storm/storm_wiki/engine.py) · [Aletheia 归档说明](../examples/aletheia/assets/upstream/README.md) |

这些型号用于初始化新课题。执行前由节点核对本机账号的型号、档位和能力。可在工作台网页或加载科研工作台插件的会话中调整。[方案运行默认值](configuration.md#方案运行默认值)


各案例只在 `deployment.defaults.model` 写一次公共模型，实例组仅保留职责、数量和实际差异。文件名、常规新会话与持续循环等不重复声明。原角色权限、字段说明、模型名单、任务完成和隔离规则保留；简化约定见 [配置入门](configuration.md)。

| 配置项 | 编辑位置 |
| --- | --- |
| Danus/Pharos 研究问题和操作偏好 | `project.yaml`、`assets/project/OPERATOR.md` |
| Xean 研究问题、完成条件和初始已知条件 | `project.yaml` |
| Virtual Lab 专家身份、会议议程、轮数及依赖总结 | `assets/lab.json` |
| STORM 主题、视角、检索设置及真实文献 | `project.yaml`、`assets/research.json`、`assets/corpus.json` |
| SciAgents 图谱、来源与选定研究路径 | `assets/graph.json` |
| Aletheia 题面与候选数上限 | `project.yaml`、`assets/limits.json` |
| 触发来源、条件和全网目标数量 | `agents.yaml` 的 `triggers` |
| 公共模型和执行端 | `agents.yaml` 的 `deployment.defaults`；唯一执行端可自动选用 |
| 各组常驻数量/本机承接容量、执行差异和限额 | `agents.yaml` 的 `deployment.instance_groups` |
| 角色权限、执行与完成条件、主节点限制 | `characters/*.yaml` |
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

任务派发统一使用 [通用触发](triggers.md)：来源记录进入条件时登记一次发生项，`roles` 表示本次全网所需角色数量；本机 `max_concurrent` 只是承接容量。被触发实例只接收绑定记录的有效读取投影，角色不再包含 `activation`。任务完成条件放在 `task_completion`，记录范围统一使用 `bound_record`。

## 3. 原始材料与运行提示词

| 配置 | 原文与来源清单 | 当前运行方式 |
| --- | --- | --- |
| Danus | `assets/upstream/danus/`、`assets/upstream/manifest.json`；原角色提示词也保留 | 新 `native_*.md` 与必要科研规则资产，直接调用状态接口 |
| Pharos | `assets/upstream/pharos/`、`assets/upstream/manifest.json` | 原科研角色和论证要求适配为原生事实提案、路线、辅助任务和反馈 |
| Xean | `assets/upstream/`、`assets/provenance.json`；原 TypeScript 和展开文本保留 | 新 `native_*.md`，用独立原生材料组织四类检查与盲证明 |
| Virtual Lab | `assets/upstream/`、`assets/provenance.json` | 原身份和科学讨论规则保留；native 提示词通过绑定任务读取当前会议输入 |
| STORM | `assets/upstream/`、`assets/provenance.json` | 原 Signature 归档；科学任务、证据和引用操作适配为原生状态 |
| SciAgents | `assets/upstream/`、`assets/provenance.json` | 六组原模板归档；native 角色按十二科学阶段读写材料 |
| Aletheia | `assets/upstream/prompts/`、`assets/provenance.json` | 公开题面按字节摘录，三角色系统指令依据论文适配 |

来源清单记录仓库、固定提交、源路径、本地路径和 SHA-256。归档材料保持原始字节；改编后的运行提示词有明确标识，不冒称逐字原文。归档的 Python、TypeScript 或 notebook 不会自动执行。

原文保存与运行实现相区分：这些原生案例保留科研方法，没有复刻上游内容 ID、专属检索函数、守护进程或调度器。原始项目工作副本可由用户编辑；来源校验用于追溯初始模板，不会强行恢复用户的问题。

## 4. 各配置的科研主线

### Danus

主控负责研究方向和任务安排，研究者提出候选，审核者在新会话中评审。事实保存在 graph，前提依赖使用原生关系和 `record_ref`；共享记忆用 list，个人草稿用实例私有 list。

研究者用 `state.propose` 向 facts/glossary 提交原生候选，没有事实直接写权。审核者只见绑定候选并可读正式前提，先保存包含版本的报告，再 `state.set_status` 原子晋升同 ID。接受事实后将 definitions 登记回 glossary，后续精确引用；退回的同 ID 版本修订重新审核。Danus 主控必读项目种子，全部角色必读通用词表；辅助探索用原生 helper 任务保持独立。项目级并发限制保证审核互斥。

审核角色绑定共同模型政策，在模型科研调用之前完成能力和所选模型/来源预检，并取得共同执行授权；详见 [执行准入](execution-admission.md)。名单并不证明数学论证正确。普通状态层检查身份、权限、引用有效性及必需结案字段，候选—成果对应、防自审和避免新调用重复入图由角色规则处理。

主控不能以自己提交新数学事实代替研究者。证明必须自包含，保持原文本数学约束、前提检查和冷启动审查方法。原 `gm_*`、`fact_submit`、内容寻址 ID 和 BM25 数据接口不再复制；检索使用状态筛选和图关系，专用状态包装脚本与 `fact_gate` 已移除。

Danus 采用上游的默认 worker 编制，3 个常驻 worker 使用 `high`，4 个使用 `xhigh`。创建预览按组展示数量和档位，主控、辅助和审核角色单独计数。[上游操作指南](../examples/danus/assets/upstream/danus/docs/operating-guide.md)

Danus 和 Pharos 的上游审核服务都为每份有效请求启动独立审核。两个工作台方案均给每个触发事件分配一个 verifier 名额，本机和项目级默认允许不同事件并行。实际并发仍受执行端、资源和项目预算约束。[Danus 审核入口](https://github.com/frenzymath/Danus/blob/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c/danus/verify/service.py#L44) · [Pharos 审核入口](https://github.com/frenzymath/Pharos/blob/aa0b72e4a7211311a3156ef7d993cd3be9f57445/pharos/verify/service.py#L41)

Danus 的主控只能由当前项目主节点执行。研究者和审核者都可以在其它成员节点运行，单次审核由触发规则的全网名额和各节点的审核容量决定。

撤销使用原生作废，并由审核角色检查后继依赖、安排重审。没有自动级联撤销程序，也没有把模型审核变成确定性数学证明器。详见 [Danus README](../examples/danus/README.md)。

### Pharos

同样使用原生事实图和提案审查，增加路线、研究指导、研究汇报及辅助任务材料。helper 由共享任务触发，只处理绑定任务；辅助结论先作为研究建议，不能绕过事实审核。每个实例的私有工作材料只属于自己。

运行提示词保留研究方法中的先查文献、直接证明与失败诊断、反例检查、路线评价和可核验的研究汇报。计算观察不能自动成为已证事实；真实计算需要节点确实提供相应执行工具。默认 worker 现在提供 custom.polynomial_probe 的有界精确计算，并把实际输入、结果和局限写入 computations；仍不复制原计算资源后端。

Pharos 另保留 expert_guidance 指令/摘要与九节完整 checkpoints，main 在改派前读取最新 worker_reports，worker 无检查点读权。与科研方法无关的多项目运维、资源隔离和文档渲染没有移植。外部定理检索可选；有界多项式计算由实际配置工具提供，不能声称有完整上游 compute。详见 [Pharos README](../examples/pharos/README.md)。

`pharos-simple` 是可独立选择的 Pharos 派生模板。运行角色和必读协议采用 MathFlow 的任务清单写法，沿用 Pharos 的事实审核，并在多路探索与核验阶段加入猜想留言板、一个常驻独立研究员及五个按任务承接的岗位。[模板说明](../examples/pharos-simple/README.md)

### Xean

Explorer 写研究笔记并提出成果候选；Coordinator 建立索引、选择检查任务，按规则汇总独立检查。研究笔记是 notes graph，检查任务是 review_tasks，检查结论是 checks。四类检查仍为 source、correctness、requirements、reconstruction；“命题提取 → 盲证明 → 重构比较”是最后一类的内部科研过程。

盲证明使用独立 proof_tasks 和 proofs 材料。proof 角色仅能读取自己绑定任务中的精确命题和允许前提，不能读取 notes、checks、review_tasks 的原证明或报告。使用通用 `state.get/query` 也不能绕过材料与字段权限。各一次性角色只能完成绑定任务。

Coordinator 核验检查记录的可信 `author.role_id`、任务引用、同一候选尝试及有效前提。只有符合配置中的全部科研要求，才向 facts 写入带 domain.proposal_ref 的成果，并发布项目完成状态。来源、正确性、要求和重构的含义写在各审核提示词中。CORRECT_STATEMENT 产生新的命题提取和盲证明任务，旧 READY 或修正报告不能替代 PASS。

原来复制的 `xean.py`、`xean_policy.py`、`read_notes/submit_*` 包装工具和隐藏 policy 角色已删除；无需 `ends_round` 工具。现在的科学接受条件由协调角色按提示词判断，框架强制普通权限、任务绑定、有效引用、状态转换和执行授权。候选与科学结果对应不由通用引用检查自动证明。协调者及相关检查角色已绑定执行前模型政策。不能将它描述为与原确定性 Python/TypeScript 接受器等价。原数字轮数控制和专用恢复命令也不再是本配置的运行机制。详见 [Xean README](../examples/xean/README.md)。

### Virtual Lab

保留团队会议和个人会议：团队由 PI 开场、专家依次讨论、PI 综合和总结；个人会议由专家回答、Scientific Critic 批评、专家修订。可独立重复，再只使用各次最终总结合并。

会议计划、发言任务、实际发言、总结引用和完成信号全部是原生状态。普通 coordinator 模型角色根据议程发布下一项任务；科学家直接保存发言并完成绑定任务。没有 Python 会议调度器、消息组装器或终局输出收割器。

科学家只读取绑定任务中的允许上下文与自己的输出。其它重复会议的发言和总结没有读取权限；协调者只为合并任务提供各次最终总结。选材的语义正确性由协调者负责，框架强制记录与字段隔离。

仅保留可选 PubMed Central（PMC）HTTP 普通工具，它返回文献；科学家用 state.append 保存实际引用的证据。默认议程十四次是有效科学家发言数，协调者和重试会额外调用模型。原 user/assistant API 数组与确定性调度不再逐条复刻。详见 [Virtual Lab README](../examples/virtual_lab/README.md)。

### STORM

保留经典方法：生成视角、逐视角访谈与检索、建立和修订提纲、分节写作、导言、去重和证据核验。来源、检索观察、问题、回答、提纲、章节和最终稿件均为原生材料。

协调角色用 work_items 发布任务。各科学角色读取绑定输入、共有来源库和自己的输出，不开放其它实例的结果正文。必要前序材料由协调者显式选入 input_text；其出处保存在原生 input_refs，不能通过引用绕过权限。

文献选择、摘录、来源关联和引用整理由角色配置完成。每个稿件记录 source_refs 的有序引用，最终 reference_refs 仍指向实际来源；正文 [1] 等是显示约定。本项目网页展示材料，不复刻原文章阅读器、来源界面或引用管理对象。

保留已有的可选 SearXNG 检索脚本；相关页面的通用浏览和目录读取复用执行端能力，不重复封装。提供的离线文献由角色读资产并写入 sources，再用状态查询与科研判断选取；不再运行 BM25、MiniLM、向量缓存或隐藏排序控制器。无证据和检索服务失败使用不同状态；没有证据不能宣称形成有来源支持的报告。详见 [STORM README](../examples/storm/README.md)。

### Aletheia

每次提交的候选触发独立核查。通过的版本保存为解答，小错回到修订者，重大缺陷以新会话从原题重做。尝试耗尽可以未解决结案。详细的题面来源、运行预算与权限映射见 [Aletheia 配置](../examples/aletheia/README.md)。

### SciAgents

保留 non-automated 科研主线的十二个科学阶段：路径释义、七字段假说、七次逐字段扩展、批评、分子建模建议、实验建议。六个科研角色通过原生任务材料交接，另有普通协调角色组织输入和汇总；因此十二阶段不等于整个项目只调用模型十二次。

图谱来源、节点、边、路径、任务、假说和研究结果全部存入原生材料。协调者通过通用资产读取与 state.append 导入 graph.json，用实际 record_ref 建关系。显式路径按输入核对；需要研究者选路时用原生图查询和角色判断，不宣称保留确定性 BFS 最短路程序。

七字段假说使用 states/hypotheses.yaml 的必需字段。七次扩展分别读取同一原假说及其目标字段；建模和实验建议读取同一份已批评草案，实验角色不读取建模回答。阶段角色仅见绑定任务和自有输出，前序出处由协调者保留。

没有图导入脚本、阶段调度器、JSON 提取器、报告拼装器或专用运行工具。没有外部新颖性验证，结果仍明确 unverified。详见 [SciAgents README](../examples/sciagents/README.md)。

## 5. 核心与配置的分工

| 能力 | 核心提供 | 配置决定 |
| --- | --- | --- |
| 科研数据 | graph/list/message board、引用、追加、状态转换、作废和同步 | 候选、报告等普通材料的字段、科学含义及依据 |
| 访问与来源 | read/write，角色/实例/步骤范围取交集，bound_record，可信 author | 各角色的动作、记录、字段和状态转换范围 |
| 执行 | 执行前模型/来源/能力准入、单轮、goal、flow、全网触发名额、真实退出后续轮 | 共同模型名单、触发规则、可选来源限制、角色循环、步骤和本地容量 |
| 审查 | 普通字段、真实引用、必需理由/证据及任务范围 | 候选—成果对应、防自审、审查充分性、结果登记与下一步研究方法 |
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


二次原项目核对还恢复了 Xean 的任务化交替、默认10科学轮次、协调者提名与外部核验凭据；检查角色只读绑定原文包及引用元数据。STORM 的原默认参数、无视角分支、通过执行端真读相关目录、每阶段输入以及导语/去重相同输入已重新对齐。Danus/Pharos 主控续接会话，其它角色冷启动，主控偏好不注入科研判断；论文正文读取复用执行端原生能力。详情见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。

## 内置方案的留言板

| 方案 | 主题如何组织 | 角色边界 |
| --- | --- | --- |
| 通用研究 | 任务进展以同一个 tasks 记录为主题；独立问题可由研究者直接开题。 | 研究者开题、回帖并可更正自己的帖子；协调者还可管理主题；审核者只在已有主题回帖。正式审核意见进入 review_feedback 列表。 |
| Pharos | 同一 worker 的首份轮报作为主题，后续每轮追加报告。主控按作者与时间读取最新报告。 | worker 仅能读自己的轮报；main 和 helper 可读，verifier 不读。轮报只追加，默认在项目网页隐藏。 |
| Xean | 驳回、补证与后续说明按同一个 proposals 记录归组；重新提交的提案单独成题。 | 协调者发表意见，explorer 阅读，独立审查与盲证岗位不读反馈。结案引用具体意见帖，更正另发补充说明。 |
| 大型程序开发、短片制作、舆情分析 | 分别按接口或缺陷、场次或连续性问题、事件及核实问题复用首帖，可向多项任务分配同一个主题。 | 负责人开题管理；执行角色在任务明确指定的主题内回帖。 |

舆情主持归纳可点开五条依据，定位原调查员及原帖正文；报告编辑可引用完整归纳或具体补证。

Virtual Lab 的发言按会议、轮次和发言任务交接；STORM 按检索、访谈和写作任务传递材料。它们沿用结构化列表。反馈所对应的科学判断、提案状态和项目完成条件继续由各自的正式材料记录。

## 工作台团队模板

在「创建项目」选择内置配置，也可从「智能体配置库」派生自己的团队。以下三套方案支持独立任务并行、按主题讨论、产物引用、返工及最终验收。

| 模板 | 团队如何交接 | 真实工具和环境 |
| --- | --- | --- |
| [大型程序开发](../examples/software_team/README.md) | 团队负责人分派产品需求、独立分析或工程任务；架构师交接接口和基线，开发者分模块提交，集成人员合并并运行测试 | 本机 Git；构建节点预装 Docker 或 Podman，以及由 `CORDATE_BUILD_IMAGE` 指定的本地工具链镜像 |
| [短片制作](../examples/film_crew/README.md) | 导演选择创意、剧本或小说入口；可交文字规划，也可继续制作参考图、镜头和成片 | 分镜绘制需要 Pillow；合成使用 FFmpeg，可用系统程序或安装 `pip install -e './profiles[film]'` 一并准备依赖。动态镜头可由节点配置的 OpenRouter 视频模型生成 |
| [舆情分析](../examples/public_opinion/README.md) | 三路按段落发布初稿与补证，主持人每五条研究发言归纳，编辑保存分渠道依据、主持帖与最终报告 | Tavily、博查、SearXNG 或共享资料；本地语料与可选情绪模型；HTML/PDF 排版依赖见模板说明 |

每份方案的 `assets/upstream/manifest.json` 固定上游提交、原文件与哈希，原许可证随档保存。工具的产物由角色直接引用。验收材料需要具体的审查记录和证据，协调者负责判断交付质量。

## 内置模板的阶段、退回与最终验收

内置模板均含一份共享的 `goal`。表中协调角色在每个工作阶段都能运行。各阶段列出的专业岗位还需满足各自的任务触发、模型和权限条件。专业岗位在自己的材料中登记审核意见、问题与返工依据，进退阶段和最终签收按下表授权。

| 模板 | 工作阶段及参与岗位 | 推进、退回与最终依据 |
| --- | --- | --- |
| 通用研究 | 拆题规划 → 研究与核验（研究者、审核者）→ 全项目验收（审核者） | 常驻任务协调主控推进或退回。审核者可从全项目验收退回研究与核验，也是唯一能确认完成的智能体。先将全项目任务置为 done，再将指向该任务的提案置为 accepted，结案证据须引用该任务。 |
| Danus | 目标梳理（helper）→ 探索与核验（worker、helper、verifier）→ 全项目验收（verifier） | main 调度及验收。verifier 负责具体事实的独立审查。main 在 project_status 引用覆盖原题的有效已核验事实。 |
| Pharos、`pharos-simple` | 路线规划（helper）→ 多路探索与核验（worker、helper、verifier）→ 路线复盘（helper、verifier）→ 全项目验收（verifier） | main 依据轮报和检查点决定继续、换路或验收。project_status 必须引用实际已核验事实。 |
| Xean | 探索（explorer）→ 独立核验（来源、正确性、要求、陈述、盲证、重构岗位）→ 结果归档 | coordinator 派工、退回和结项。search_runs.finished 引用正式接受记录，或在最后的核验队列清空后引用已完成的探索任务并写明轮次耗尽。 |
| Virtual Lab | 议程准备 → 会议与修订（会议主持、参会专家与批评者）→ 会议验收 | coordinator 安排各轮及独立合并，必要时退回会议。lab_status 引用已保存的会议总结，确认的是会议交付。 |
| STORM | 视角规划（相关主题、视角）→ 访谈检索（访谈、检索词、专家）→ 提纲与写作（提纲、分节、导语、润色）→ 文章验收 | coordinator 推进和退回。campaign.completed 引用已归档文章；检索阻塞或无证据可继续补证。 |
| SciAgents | 路径释义（ontologist）→ 假说与扩展（scientist、expander）→ 评议与建议（critic、modeling、experimental）→ 报告归档 | coordinator 根据评议安排返工，campaign.protocol_complete 必须关联正式保存的待验证报告。 |
| Aletheia | 生成证明（generator）→ 独立验证（verifier）↔ 修订证明（reviser）→ 通过核验后归档，或按尝试上限归档 | coordinator 依据独立意见决定修订或重新生成。problems.finished 附解决记录或未解记录及原因。 |
| 大型程序开发 | 需求与分流（产品、数据分析）→ 架构设计（架构、产品）→ 模块开发（开发者）→ 交付验收（集成与测试） | 团队负责人推进、退回并签收 delivery.accepted。程序交付核对通过的检查，单项文档或问答可直接进入交付验收。 |
| 短片制作 | 剧本规划（编剧）→ 镜头制作（分镜与画面）→ 剪辑合成（剪辑）→ 交付验收 | 导演推进、退回并签收 delivery.accepted。文字规划可从剧本规划直接转验收；成片按实际剪辑版本验收。 |
| 舆情分析 | 界定议题 → 并行调查（新闻、媒体、历史数据）→ 报告编写（报告编辑）→ 报告验收 | 论坛主持人全程参与，缺证退回并行调查，修稿退回报告编写。主持人依据已归档的有来源报告签收 delivery.accepted。 |

项目总览显示本阶段可运行的角色、可以切到的阶段和最终验收人。完成后可点开有网页读取权限的验收记录。阶段与证据类型由程序核对，论据的质量、原题的覆盖程度和是否需要返工由相应岗位判断。已有项目采用时保存的方案仍对应原有版本。
