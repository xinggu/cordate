# STORM：用原生状态与角色配置表达多视角研究

下文为方案内的逻辑路径。对已初始化的课题，从网页直接编辑；在磁盘上将改过的文件保存到课题的 `config/` 下，相同路径的共享文件由框架自动读取。

本配置保留经典 STORM 的科研方法：相关主题与视角生成、逐视角访谈和证据检索、初稿提纲、基于访谈的提纲修订、分节写作、导言与去重。它适用于专题资料研究和文献综述草稿，不把生成的文章当作经过同行评审的科学结论，也不包含 Co-STORM。

**全部科研状态由本框架管理。** 来源、问题、访谈、提纲、章节、引用关系、文章、反馈与项目进度都是普通状态材料。`deployment.extensions: []`；没有 STORM 专用状态管理器、Python 编排器、隐藏 policy 角色、引用编号服务、搜索索引数据库或原网页展示系统。材料直接由框架网页和统一导出接口展示。

保留原有 `tools/scripts/search.py`，用于配置的 SearXNG 科研检索。相关页面的通用访问、下载和标题/目录读取使用执行端已有原生能力，不另加方案工具；失败时用 N/A，不编造已读页面。

## 配置约定

`states/`、`characters/` 和 `flows/` 的文件名就是标识，不在文件中重复声明 `id`；同名显示名称、共享作用域、默认新会话和无限循环均由系统补齐。真正影响科研过程的字段解释、权限、模型准入、任务契约与工具选择仍显式保留。

本节点的公共型号只在 `agents.yaml` 的 `deployment.defaults.model` 填写一次；某组需要不同型号时再在该组覆盖。配置只有一个执行端时系统自动选用。`init --model` 会更新本机默认型号及模板中需要匹配的模型准入名单；名单是执行资格要求，仍与本机型号选择分别配置。

实例私有材料仅由材料的 `scope: instance_private` 和角色读写权限表达；角色不再重复列出 `private_states`。本例显式写出的 `native_*` 提示词路径、只读/写入范围、任务绑定和必读资产都有实际作用，不应为了减少行数而删除。

## 配置优先原则

移植科研智能体时先问“研究者需要哪些材料、角色、任务和交接规则”，再用框架的 YAML、提示词、graph/list/message_board、record_ref、权限、任务系统及 flow 表达。对方用文件、数据库、对象、缓存或特殊网页来管理这些内容，不构成移植其管理脚本的理由。

原项目如何向模型拼接文本、给来源编号或向用户展示文章，可以用当前框架的任务材料、提示词和网页表达。原状态展示形式不是科研方法本身。只有真实外部服务访问、计算或确实缺少的科学工具操作，才需要配置内脚本。

## 此前保留的内容，现在怎样实现

| 内容 | 它实际做什么 | 当前原生表达 |
| --- | --- | --- |
| 多视角访谈和顺序 | 产生 persona；依次提问、生成查询、读取证据、回答，再提出下一个问题 | coordinator 通过 `task.delegate` 创建绑定 `tasks`，科研角色由运行器按任务派发，`results` 保存产出 |
| 前序输入构造 | 把本视角历史、问题、提纲或章节交给下一步 | 任务的 `input_text` 保存该步必要输入；`input_refs` 保存原生出处，供协调者核验 |
| 用户资料导入 | 从提供的文本片段建立研究材料 | 协调者用框架现有 `custom.read_asset` 分页读取文件，再通过 `state.append` 写 `sources` |
| 本地证据选择与截取 | 根据当前问题或章节挑出有关材料，保留必要上下文 | 原生查询与科研角色选择，不复制 BM25、MiniLM、向量库和旧窗口裁剪代码 |
| 引用绑定 | 说明正文依据哪些实际材料 | `source_refs`、`reference_refs` 使用原生 `record_ref`，不存在或无读取权的引用由核心拒绝 |
| 编号与全文整理 | 将各章节的 `[1]` 等显示数字统一到最终稿 | 由写作、润色和协调角色依据原生来源引用整理；数字只是稿件显示方式，没有独立编号管理器 |
| 缺证据、失败、修订 | 区分缺材料、请求故障、科研输出不足和 worker 结束 | `retrievals`、`feedback`、`tasks` 阶段结果和已有运行器；无 `resume` 计数器或重复运行账本 |
| 外部检索 | 向 SearXNG 发出 HTTP 请求并取得当前真实搜索片段 | 配置内普通 `searxng_search` 工具；这是实际外部 I/O，不是状态管理 |

删除了 `storm.py` 和 `storm_policy.py`。原文处理函数只在上游源码归档中保留，研究执行不加载它们。源码核验脚本移到 `scripts/`，不是运行工具。

## 十一个普通模型角色

| 角色 | 科研工作 |
| --- | --- |
| `coordinator` | 导入允许的材料，安排研究任务，调用可选外部检索，检查来源关联，组织最终报告 |
| `related_topics` | 提出相关主题／页面建议；没有实际页面材料时不编造提纲 |
| `perspectives` | 形成相互补充的研究视角；额外保留原 Basic fact writer |
| `interviewer` | 依据本视角历史逐次提出新问题，必要时明确停止 |
| `query_writer` | 将当前问题表达为实际搜索词 |
| `expert` | 根据真实材料回答，缺材料时明确不能回答 |
| `outline_drafter` | 生成初步文章结构 |
| `outline_refiner` | 按访谈和证据修订结构 |
| `section_writer` | 根据相关证据分节写作，保存该稿的来源顺序 |
| `lead_writer` | 按实际章节写导言，不新增无依据结论 |
| `polisher` | 去除重复，保留限定条件、争议与正确的来源关联 |

协调者是一个明确配置的模型角色，会产生额外调用。原 Python 控制器的确定性排序和接受逻辑不再运行，因此不承诺相同调用次数、消息字节、窗口裁剪或原算法输出。保留的是科研方法以及原始材料，不是上游运行系统。

协调者默认在主节点运行；科学任务角色可在任意获准节点执行，按共享状态承接绑定任务。任务由顶层 `tasks:` 编译生成，状态使用框架原有机制，无需 STORM 的节点服务。

## 八种原生材料

| 材料 | 科研含义 |
| --- | --- |
| `tasks` | 十一种科研任务类型、绑定输入、阶段结果与证据；由 `agents.yaml` 的 `tasks:` 编译 |
| `sources` | 实际获得的来源片段、真实标识、标题、取得方式和限制 |
| `results` | 角色直接保存的科学输出，带绑定任务与实际来源引用 |
| `retrievals` | 实际查询、成功／空结果／失败及相应来源引用 |
| `articles` | 最终稿件、主要证据、完整来源顺序、章节出处和局限 |
| `feedback` | 对材料或结果的具体限制与修改要求 |
| `campaign` | 研究主题、目标、进行／阻塞／缺证据／完成状态 |
| `user_messages` | 框架统一保存的用户消息 |

全部使用原生 list，字段含义在各自 YAML 中说明；没有为了数据名称不同而另造存储类型。需要更细的论断或文献关系时可以配置 graph 和原生边，不需要引入上游图谱系统。

### 输入与权限边界

科学角色只能读取绑定给自己的任务记录（`bound_record`，且字段投影只包含本次输入，不暴露 `input_refs`），以及自己实例已经写过的结果。它不能通过知道记录 ID 来读取另一视角的访谈、其它任务结果或下游草稿。

协调者把当前科学步骤需要的内容忠实写入任务 `input_text`；对应 `input_refs` 仍保存在原生状态中，但对任务角色隐藏。输入可以是问题、本视角历史、选定提纲或章节草稿，不需要复刻 DSPy 的文本拼接器。协调者必须遵循最少必要原则；框架不自动判断一段任意文字是否混入了其它视角内容。

来源是共享文献库，科研角色可在其权限内查找额外材料；若使用了新材料，必须在结果中列明实际引用，不假称它属于原输入。本例保留视角访谈记录隔离，不承诺原固定检索窗口完全相同。

协调者不能直接向 `results` 写入自己冒充专家的结果。它依据框架生成的 `author.role_id`、实际任务引用和结果正文检查任务完成。科学角色先提交结果，再用 `task.reply(result="done", output={"summary": ..., "result_refs": [结果]}, evidence_refs=[结果])` 完成绑定任务；`done` 要求本次执行实际写入的证据，缺少结果的 done 被程序拒绝，`blocked` 要求理由与摘要。项目完成同样要求真实 `articles` 证据，但该结果是否满足研究目标仍由科研角色判断。

## 来源与编号的关系

来源身份是 `{material,id}`，例如某项 `sources` 记录。稿件中的 `[1]` 只表示当前有序 `source_refs` 的第一项。最终文章保存自己的 `reference_refs`，根据最终顺序显示编号。

框架硬保证引用存在和当前身份具有读取权。角色负责检查引用材料的类型、内容、适用范围和是否支持相应论述；编号一致性也由写作／协调提示词处理。不得把可读取记录的存在性宣称为自动证明引用支持论断。

真实搜索结果保存实际片段，不将搜索摘要冒充网页全文。没有支持材料时，expert 保留原来的不能回答语义；协调者将项目置为 `no_evidence`，不编造一篇有依据的报告。`articles` 要求实际的 `primary_source_ref`，但核心不会替角色判断这项来源是否科学有效。

## 输入和外部检索

第一次启动前在根目录 `project.yaml` 写入研究主题。在 `assets/research.json` 设置视角数、每个视角的问题上限、查询数和是否去重。它们是协调角色遵循的研究规则；通用运行器的执行／额度硬约束仍在 `agents.yaml`。

默认 `retrieval.backend` 为 `provided`。`assets/corpus.json` 为已有文本片段数组：

```json
[
  {
    "url": "urn:your-project:paper-001",
    "title": "实际文献标题",
    "description": "实际作者、年份、材料性质或限制",
    "snippets": ["已取得的原文或摘录，保留必要上下文。"]
  }
]
```

默认两份材料是明确标记的合成教学示例，不是真实文献。正式研究前应替换。协调者使用通用资产读取与状态接口导入，不会把任意推荐 URL 当成已读证据。相关 Wikipedia 目录由执行端实际提供的浏览/阅读能力取得；没有 PDF 管理或隐藏文件监控程序。

需要在线检索时把 backend 改为 `searxng`，在节点环境中设置 `SEARXNG_URL`；服务要求认证时另设 `SEARXNG_API_KEY`。工具使用 GET `q=...&format=json`，返回实际 URL、标题和片段，不读写状态、不做本地排序、不保存查询缓存、不改文章。

- 成功得到有片段结果：工具返回 `outcome=success`。
- 成功但没有可用片段：返回 `outcome=empty`。
- 缺端点、HTTP 错误或响应格式错误：返回明确错误，不伪装成没有文献。

协调者据实际工具结果写入原生 `sources` 和 `retrievals`，保存限制。发生故障时记录 blocked；用户修复环境或提供材料后，可在新轮次继续，保留原失败记录。不会通过删除旧证据或重复提交未知操作假装恢复成功。

## 原始材料与适配

固定上游提交：`fb951af7744dab086e34962e9bc6fe878e145f83`，MIT 许可证。`assets/upstream/` 的 16 份文件、11 份原 Signature 提示词以及归档中六个原函数的哈希均保持不变，见 `assets/provenance.json`。

角色实际使用 `prompts/native_*.md`，保留原科学指令并补充原生任务、状态和引用操作。原提示词仍以原文件名保留。上游源码、原函数、界面和数据结构只用于出处追溯，不因为存在于配置目录而参与执行。

本版不再移植 BM25／MiniLM、固定字词窗口、旧 citation parser、原 controller 或显示系统。材料选择、剪裁、排序、编号和稿件合成写为角色规则。若未来某项课题确实需要特殊检索算法，应先说明缺少的具体科学操作，再作为无独立状态库的普通工具接入，不能把“还原对方实现”当成缺口。

## 创建、运行与验证

```bash
python scripts/bootstrap.py
.venv/bin/python -m cordate init workspace/storm --template storm --model YOUR_MODEL_ID
.venv/bin/python -m cordate validate workspace/storm
.venv/bin/python -m cordate doctor workspace/storm
```

配置实际模型认证，编辑主题和真实资料后启动 `run workspace/storm`。需要先看工作台可使用 `--no-auto-drive`；这个选项不会启动隐藏的研究初始化器或派发模型。原生角色不要求 `separate_system_prompt`、`conversation_messages` 或 `end_on_tool` 等上游消息兼容能力，但执行端仍须满足所选模式、工具和隔离要求。

```bash
.venv/bin/python examples/storm/scripts/verify_sources.py
.venv/bin/python scripts/run_tests.py test_storm_profile.py
```

测试使用真实 Node、Runtime、状态和工具调用，覆盖完整多视角任务链、来源引用、任务／跨视角结果权限、无证据分支、失败退出后新轮次，以及 SearXNG 请求协议、真实空结果和错误的区分。它们不调用付费模型或在线搜索服务，也不证明模型的科研判断正确。

## 任务配置与单项输入

`agents.yaml` 的顶层 `tasks:` 定义十一种任务类型，与十一个科研角色一一对应：`related_topics`、`perspectives`、`interviewer`、`interviewer_plain`、`query_writer`、`expert`、`outline_drafter`、`outline_refiner`、`section_writer`、`lead_writer`、`polisher`。全部为 `dispatch: dedicated`、P2、不可抢占，由 coordinator 通过 `task.delegate` 创建；coordinator 可用 `task.set_priority`、`task.resume`、`task.cancel` 管理未终态任务。

每种任务类型声明同一组八项科学输入：`instruction`、`topic`、`perspective`、`turn`、`input_text`、`evidence_text`、`input_refs`、`source_refs`，以及共同的 `summary` / `result_refs` 结果。实例启动时只注入其绑定任务的可读字段；`input_refs` 原生保留供 coordinator 追溯，但不出现在科学角色的字段投影中，其它任务也不会进入初始输入。其它材料仍按角色权限读取；角色文件不再包含 `task_completion` 或重复的触发规则。

任务 `done` 必须由承办角色用本次执行写入的 `results` 作为 `evidence_refs`；`blocked` 必须给出理由与摘要，未完成或未确认退出的执行保留任务待下一轮。已完成任务和已确认退出的实例由运行器清理，不能把退出当作科学完成。各角色组的 `max_concurrent` 只控制本机承接容量，执行前仍须通过模型和共同授权检查。

## 来源定位与修订

sources 可选 locator、version、retrieved_at、excerpt_kind 和 corrects/correction_reason。元数据未知就省略，不把记录创建时间当成抓取时间；不把搜索片段当成全文。corrects 是追加出处勘误，不自动重定向旧引用；实质来源变化时由协调者检查受影响研究结论。


## 二次核对：原分支和输入依赖

原默认科学参数已恢复：3 个生成视角另加 Basic fact writer；每个访谈最多3问；每问最多3查询、每查询3结果；每节 retrieve_top_k=3，与 search_top_k 分别配置；remove_duplicate 默认 false。原模型/检索后端仍由本框架配置，不声称复制了上游嵌入排名。

disable_perspective=true 时只发一条 interviewer_plain 路线，perspective=""，直接加载原 AskQuestion；有视角时 interviewer 加载原 AskQuestionWithPersona。两个原提示词不混在同一科学调用中，不增加一次额外调用。相关主题建议后，先取得真实相关页目录，再交 perspectives；完全不可用时保留 N/A 分支。

来源全文只向 coordinator 开放；科学角色收到本次绑定任务的 evidence_text 和有序 source_refs，来源库只开放元数据，不再允许读取其它视角的片段。每步只带原步骤应见的文字：related_topics 与 outline_drafter 只有题目；query_writer 是新问题；expert 是新问题及实际检索片段，不是完整访谈；outline_refiner 是草提纲与访谈；section_writer 是本节提纲与选定证据。

导语和可选去重分别收到**同一份原始文章正文与引用映射**。polisher 不读刚生成的导语；最终由 coordinator 合并导语与去重正文。这个输入关系来自原 PolishPageModule.forward，不是把 lead 当作改写链的上一步。普通用户消息只提供给 coordinator，科学阶段从修正任务取得明确输入。

新增 evidence_text 字段与 interviewer_plain 角色已同步安装模板；旧运行库请采用新方案，不直接覆盖 schema。角色仍负责科学语义和忠实选材；字段权限、引用与绑定任务由框架强制。

本模板不使用系统 `goal` 阶段、材料触发器或旧 `work_items` 队列。科研阶段由 coordinator 在任务中维护；只有 `articles` 已提交且覆盖原研究目标时，coordinator 才能把 `campaign` 置为 `completed` 并引用该文章，工作台据此确认项目完成。无证据分支保留 `no_evidence`，故障保留 `blocked` 并可继续补证。详见 [agents.yaml](agents.yaml)、[原生任务协议](assets/native/protocol.md) 与角色权限。
