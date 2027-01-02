# SciAgents：用原生任务与状态配置表达科研流程

方案使用 Pi，并采用上游[模型配置](assets/upstream/ScienceDiscovery/llm_config.py)对应的 `openai/gpt-4o`。加载时显示实际设置。可在课题运行设置或科研工作台插件会话中调整。

下文为方案内的逻辑路径。对已初始化的课题，从网页直接编辑；在磁盘上将改过的文件保存到课题的 `config/` 下，相同路径的共享文件由框架自动读取。

本例采用 [SciAgentsDiscovery](https://github.com/lamm-mit/SciAgentsDiscovery/tree/c5c30451b29cba813a11b5ce078909a214dad9f2) 的 non-automated 科研方法：选择知识图谱路径，解释概念和关系，提出七字段假说，分别展开七个方面，进行批评，再提出建模和实验研究重点。固定来源提交为 `c5c30451b29cba813a11b5ce078909a214dad9f2`，Apache-2.0 许可。

**当前配置没有 SciAgents 专用运行脚本或运行扩展。** 图谱导入、路径记录、任务发布、前序输入选择、结果保存和报告整理都通过本项目的原生状态、原生任务与普通模型角色完成。`deployment.extensions: []`，自定义工具只有 `custom.read_asset`，用于读取明确允许的输入文件。原 `sciagents.py`、`sciagents_policy.py` 和隐藏 `policy` 服务角色已移除。

## 任务模型：9 个材料

材料从原来的 10 个（含 `goal`、`work_items`）收敛为：

`tasks`、`knowledge_graph`、`paths`、`sources`、`results`、`hypotheses`、`research_reports`、`campaign`、`user_messages`。

移除了 `goal`、`work_items` 和全部 6 条材料触发器。`tasks` 由 `agents.yaml` 顶层 `tasks:` 编译生成；六种任务类型对应六个科研角色：

| 任务类型 | 角色 | 派发 | 输入与结果 |
| --- | --- | --- | --- |
| `ontologist` | ontologist | dedicated | 路径/来源限定；写 `results`，任务结果带 `output_ref` |
| `scientist` | scientist | dedicated | 路径与本体的解释；写七字段 `hypotheses`，任务结果带 `output_ref` |
| `expander` | expander | dedicated | 原七字段假说与单个 `target_field`；写 `results` |
| `critic` | critic | dedicated | 路径、本体、原假说和七项扩展；写 `results` |
| `modeling` | modeling | dedicated | 完整批评稿与批评报告；写 `results` |
| `experimental` | experimental | dedicated | 与 modeling 相同的批评稿；不读取 modeling 答案；写 `results` |

六个任务均由 coordinator 用 `task.delegate` 创建。任务输入 `domain.input` 保存 `role`、`research_input`、`stage`、`ordinal`、`path_text`、`source_summary`、`path_ref`、`input_refs`，expander 另有 `target_field`。其中 `path_ref` 与 `input_refs` 仅协调者可见，不进入科研角色的任务投影。角色完成领域材料写入后，通过 `task.reply(result="done", output={"output_ref": <产物引用>}, reason=..., evidence_refs=[<产物引用>])` 结案；无产物或证据引用会被拒绝。

## 保留的科学方法

| 科学次序 | 角色 | 科学输入与工作 |
| --- | --- | --- |
| 1 | `ontologist` | 定义选定路径中的所有概念，解释每条关系 |
| 2 | `scientist` | 根据同一路径和概念解释，提出七字段研究假说 |
| 3–9 | `expander` | 每次只针对一个字段；都基于相同的原始七字段假说，不能把前一次扩展当作下一次的原稿 |
| 10 | `critic` | 阅读概念解释、原始假说与全部七项扩展，给出总结、批评和改进建议 |
| 11 | `modeling` | 从已批评的科学草案选出建模重点并提出研究计划 |
| 12 | `experimental` | 从同一份已批评草案选出实验研究重点，不读取第 11 阶段的建模答案 |

七字段为 `hypothesis`、`outcome`、`mechanisms`、`design_principles`、`unexpected_properties`、`comparison`、`novelty`。本例采用该固定字段顺序。`hypotheses` 的 YAML 逐字段要求非空文本；设计原则原本为列表时保留为文字列表。无需从一段模型回复中用 Python 正则提取 JSON。

**12 指科学阶段数，不是整个项目严格只有 12 次模型调用。** coordinator 是普通模型角色，会读取状态、创建任务、检查结果并整理报告；它的轮次以及失败后的重试都会额外调用模型。本例保留科学内容和输入依赖，不承诺上游确定性函数调用序列或 token 序列等价。

各角色实际使用 `prompts/native_*.md`，科学方法和操作约定在 `assets/native/scientific-protocol.md`。每项任务由原生任务系统绑定一个 dedicated 执行实例；不同角色拥有不同权限，共享 `tasks` 连接角色，无须构造另一个 Python 调度器。

## 原生材料与权限

| 材料 | 结构与用途 |
| --- | --- |
| `tasks` | 六类科学阶段任务、绑定输入、阶段结果与证据引用 |
| `sources` | 来源标识、引文、证据性质 |
| `knowledge_graph` | 原生概念节点和关系边；来源使用 `record_ref`，端点使用原生 relation |
| `paths` | 有序节点、边、来源引用，以及选路理由 |
| `results` | 非 scientist 阶段的完整分析正文及任务引用 |
| `hypotheses` | 初始七字段假说及其任务引用，保持原稿不可变 |
| `research_reports` | 原生 Markdown 研究提案，引用路径、假说和全部 12 阶段成果 |
| `campaign` | 指向已提交报告的流程完成信号 |
| `user_messages` | 框架统一的用户消息 |

协调者可读全部科研材料并通过 `task.delegate`/`task.cancel` 管理任务，但没有代写 `results` 或 `hypotheses` 的权限，也不能用普通 `state.*` 修改任务。六个科研角色只能读取自己的绑定 `tasks` 投影和自己已提交的输出；只能写对应输出材料、通过 `task.reply` 完成当前任务，不能发布其它任务或项目完成信号。`path_ref`、`input_refs` 只供协调者核验，不会变成科研角色读取整个状态库的授权。

这个范围保证了关键隔离：七次扩展不会直接读取其它扩展结果；实验重点角色不能直接读取建模重点结果。协调者必须忠实地选择和复制准许的正文。状态层能强制记录/字段权限与引用有效性，但不能自动证明一段被选中的文字既充分又忠实，也不会判定科学内容正确。

## 图导入与路径选择为何无需原脚本

`assets/graph.json` 继续是简单输入文件。协调者使用通用资产读取工具检查来源、节点、边和选择，然后用状态接口依次写入：

1. 来源记录；
2. 引用来源的概念节点；
3. 引用实际端点和来源的关系边；
4. 引用已提交节点、边、来源的研究路径。

输入的 ID 只用于对照和去重，记录之间引用使用框架返回的实际 ID。边的 `relation.type` 保留输入关系原文，不统一降成无科学含义的通用关系。框架拒绝不存在或无读取权的来源/端点/结果引用；重复输入标识、连通性和语义一致性由协调角色检查。程序启动成功不再意味着隐藏导入器已经验证全部输入。

默认 `selection.mode: explicit` 采用用户给出的有序节点与边，最容易核对。也可给出研究目标，由协调者通过原生图查询选择连接路径，并以 `researcher_selected` 保存理由。原先的确定性 BFS 和嵌入匹配没有保留：模型按提示选择路径不等于程序已经证明它是最短路。

输入错误时应修正来源或路径，不为凑齐图而创造论文或关系。已用于任务的路径保持稳定，之后的输入文件修改不能悄悄改变既有研究的依据；一个不同图或研究尝试使用新项目或明确的新记录。

## 科学任务、失败与完成

coordinator 按照方法资产创建下一项任务；科研角色写原生结果，拿到 `committed` 后再用 `task.reply` 提交 `output_ref` 与 `evidence_refs`。coordinator 检查实际结果的 `task_ref`、可信 `author.role_id`、内容、`domain.outcome=done` 和证据状态，再安排后续任务。科研角色不能修改已完成任务；coordinator 只能用 `task.cancel` 取消仍为 pending/claimed/active/waiting 的任务，不能用普通 `state.*` 代写任务结论。

真实 worker 退出后按配置进入下一轮。未形成结果的失败任务保持 `pending`，不需要共享运行回执、专用重试账本或人工重启计数。尚未确认退出时，不得开启重叠 worker。工具写入结果未知时继续追踪原操作，不能制造替代提交。

如果一个已完成阶段的结果不充分，旧任务和产物保留为不可变历史并从有效结果中排除；coordinator 用 `task.cancel` 取消仍打开的受影响依赖任务并写明原因，再发布同一路径、同一次序的新任务。旧产物继续用于追溯，去重和有效成果选择排除 cancelled/void 任务及不合格输出。这样无需重开完成记录或增加重试计数系统，科学阶段也不会永久卡住。

格式约束由原生 schema 和任务输入/结果契约执行；科学充分性和阶段输入选择由角色提示词负责。不能把一个已终止调用或空任务标题当成阶段成果。coordinator 没有给假说作科学背书的能力。

最终报告保持 `proposed` / `unverified`。`campaign.outcome: protocol_complete` 仅表示研究提案、批评及两个最终研究方向已整理完成；没有运行分子模拟、生物实验，也没有自动完成新颖性检索。前者写建模计划，后者写实验计划，均不应被描述成实际研究结果。

## 原文与适配差异

上游源码、两个 notebook、说明与许可证在 `assets/upstream/` 中保留；六份原角色提示词和六份原 user 模板保持原始字节。`assets/provenance.json` 记录固定提交、来源路径、提取位置和 SHA-256。它们供追溯，不是当前运行控制器。

运行提示词 `prompts/native_*.md` 与协议资产保留原方法的概念覆盖、机制分析、量化建议、七方面展开、批评和两种研究重点，改用原生任务输入、`task.reply` 和证据输出；原 `prompts/*.md` 与 `assets/prompt-templates/` 仍是逐字归档。

| 旧实现 | 当前处理 |
| --- | --- |
| Python 图导入与数据映射 | 普通 coordinator 读取输入资产并操作原生 graph/list |
| Python BFS 选路 | 默认显式路径，或角色使用原生图查询选路；不宣称确定性最短路等价 |
| 隐藏 policy 派发十二次调用 | 原生 `tasks` 六种任务类型和 coordinator 明文科学依赖表 |
| Python 拼接每轮提示词 | 角色读取绑定任务 `domain.input` 的许可科学输入 |
| JSON 正则提取与七字段解析 | `hypotheses` YAML 的七个必填字段 |
| Python 拼装最终 Markdown / 上游 PDF、CSV | coordinator 直接写原生研究报告，由本项目网页展示 |
| 专用模型和会话封装 | 框架选择的执行端与普通新会话轮次 |

## 启动与验证

```bash
.venv/bin/python -m cordate init workspace/sciagents --template sciagents
.venv/bin/python -m cordate validate workspace/sciagents
.venv/bin/python -m cordate doctor workspace/sciagents
```

默认使用 `pi`，按框架执行端文档配置认证。第一次启动前编辑 `assets/graph.json`，提供自己的图、路径和真实来源，再运行 `run workspace/sciagents`。默认图是纤维素—孔隙—吸水—力学响应的手写演示材料，没有实际论文、实验、测量值或新颖性结论。初始化仅加载配置和常驻协调角色；图记录由该角色运行后通过状态工具写入。

```bash
.venv/bin/python scripts/run_tests.py test_sciagents_profile.py
```

测试使用真实 Node、Runtime、SQLite、任务和状态工具，覆盖无扩展启动、原文哈希、原生图和引用、12 个科学阶段的受控闭环、七字段约束、任务输入投影与隔离、实验角色不能读建模答案、错误引用拒绝、取消与重发、确认退出后重试。测试使用受控科学回答，验证配置和接口边界，不调用付费模型或证明数学/科学结论正确。

## 来源定位与修订

`sources` 可选 locator、version、retrieved_at、excerpt_kind 和 corrects/correction_reason。元数据未知就省略，不把记录创建时间当成抓取时间；不把搜索片段当成全文。corrects 是追加出处勘误，不自动重定向旧引用；实质来源变化时由协调者检查受影响研究结论。

选路前必须核对 `project.yaml` 的实际研究问题。示例图或固定路径若与新问题无关，保留输入缺口，不能换标题后把教学图流程当成实际课题完成。原非自动化 12 阶段及各阶段输入依赖保持。

本模板不使用 `goal` 阶段或材料触发器；项目完成由 coordinator 追加引用全部阶段成果的 `research_reports`，再追加 `campaign` 的 `protocol_complete` 记录确认。各任务输入/结果与权限见 [agents.yaml](agents.yaml) 和 `characters/permission-limits.json`。
