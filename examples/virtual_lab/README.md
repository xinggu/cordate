# Virtual Lab：会议方法的原生配置

方案使用 Pi，并采用上游[模型常量](assets/upstream/src/virtual_lab/constants.py)对应的 `openai/gpt-5.2`。加载时显示实际设置。可在课题运行设置或科研工作台插件会话中调整。


下文为方案内的逻辑路径。对已初始化的课题，从网页直接编辑；在磁盘上将改过的文件保存到课题的 `config/` 下，相同路径的共享文件由框架自动读取。

本例将 Virtual Lab 的科研讨论方法表达为本框架的文件、角色、任务和状态配置：团队讨论、专家与批评者交替、独立重复、最终总结合并。所有会议、发言、总结索引和检索证据都在原生状态材料中；实例直接调用 `state.*`。

**没有 Virtual Lab Python 会议控制器、消息适配器、独立状态系统或运行扩展。** `deployment.extensions: []`。角色行为与顺序写在提示词中，任务交接由框架已有的 task 触发、权限和循环机制实现。数据由本框架网页展示，不移植上游展示或文件导出程序。

## 配置约定

`states/`、`characters/` 和 `flows/` 的文件名就是标识，不在文件中重复声明 `id`；同名显示名称、共享作用域、默认新会话和无限循环均由系统补齐。真正影响科研过程的字段解释、权限、模型准入、触发条件与工具选择仍显式保留。

本节点的公共型号只在 `agents.yaml` 的 `deployment.defaults.model` 填写一次；某组需要不同型号时再在该组覆盖。配置只有一个执行端时系统自动选用。`init --model` 会更新本机默认型号及模板中需要匹配的模型准入名单；名单是执行资格要求，仍与本机型号选择分别配置。

实例私有材料仅由材料的 `scope: instance_private` 和角色读写权限表达；角色不再重复列出 `private_states`。本例显式写出的 `native_*` 提示词路径、只读/写入范围、任务绑定和必读资产都有实际作用，不应为了减少行数而删除。

## 文件和来源

固定上游 [zou-group/virtual-lab](https://github.com/zou-group/virtual-lab) 提交 `8a3a4fd9ccc0cd297bd523751e03bc9527c91832`，MIT 许可。9 份上游源文件、原始角色提示词、原科学综合/总结/合并片段、许可证和 SHA-256 清单继续保存在 `assets/upstream/`、`assets/provenance.json` 与原 `prompts/*.md`，均不改写。

实际科学家角色使用 `prompts/native_*.md`，其中保留原身份文本并明确适配原生状态操作。PI 和 Scientific Critic 的身份来自上游，Statistician 和 Signal Processing Scientist 是明确标注的示例学科身份。协调角色使用 `native_coordinator.md`；它是本框架中的普通模型角色，没有隐藏管理员权限。

`assets/lab.json` 保留议程配置，`assets/prompt_fragments.json` 保留上游原片段，`assets/native/` 说明操作和材料。原始源码是追溯资料，不会作为科研程序自动执行。

## 科研流程如何配置

| 部分 | 原生配置的表达 |
| --- | --- |
| 团队会议 | 协调者读取议程、成员顺序和 num_rounds，发布 PI 开场、各成员发言、轮间综合和最后总结任务 |
| 个人会议 | 专家初次回答，Scientific Critic 批评，专家修订；按 num_rounds 重复 |
| 独立重复 | 每个 run_key 创建独立任务；任务只带本会议先前发言和允许的公共输入 |
| 合并 | 所有重复完成后，合并任务仅带最终总结，要求标明各总结的贡献与选择依据 |
| 议程之间的依赖 | summaries_from 对应原生 summary 引用，完成后才能作为后续输入 |
| 失败与继续 | worker 确认退出后按框架规则继续；未提交回答的任务仍 pending |
| 完成 | coordinator 在所有议程有有效总结后写 lab_status；只表示讨论完成 |

团队 N=0 时只有 PI 初次回应；个人 N=0 时只有专家初次回答。团队有 N 轮时，成员严格按配置顺序发言，中间由 PI 综合，最后 PI 总结。合并按 MERGE_PROMPT 提取各次结果的最佳成分，并用 merge_rounds 指定批评/修订次数。

默认议程包含两个独立团队会议，各五次科学家发言；一个合并发言；一个三次发言的个人会议，因此是 **14 次有效科学家发言**。新增协调者的轮次和失败重试会增加实际模型调用。这里不再承诺原 API 消息数组、逐 token 调用序列或原确定性调度器等价。

## 八份原生状态材料

| 材料 | 保存什么 |
| --- | --- |
| meetings | 每个独立会议或合并会议的计划快照和完成状态 |
| turn_tasks | 当前科学家工作、议程、问题、规则和显式允许的上下文 |
| turns | 科学家直接提交的完整发言，通过 task_ref 关联任务 |
| sources | 一条记录保存一篇文献或一段可独立引用的真实证据 |
| retrievals | 实际查询、结果/空结果/失败，以及对应 source_refs |
| summaries | 指向最终 turns 的索引和上游总结引用；不重复复制正文 |
| lab_status | 项目讨论完成信号及总结引用 |
| user_messages | 框架统一用户消息 |

所有记录使用框架 ID，关系使用 `record_ref`。没有另算会话 ID、镜像一份会议数据库，或单独保存 worker 运行日志。

### 独立重复与阅读权限

科学家只可读取正在执行的 `bound_record`，而且只见明确允许的任务字段。会议全集、其他实例的发言、其它任务和总结材料不授予一般读取权。任务保存的 meeting_ref/context_refs 对科学家隐藏，保留给协调者核验来源。即使知道另一个记录 ID，也不能通过 `state.get/query` 读取。

科学家可以读取自己写的发言和检索结果，用于同一任务的失败恢复；任务实例不被调度为另一次会议的实例。新的发言任务总是新会话，因此不会自动带入另一次重复的对话。

**协调者负责选材正确性，状态层负责阅读边界。** 协调者只应把本会议已有发言、允许的前置总结和实际检索证据放进 context；合并只带最终总结。核心不会自动判断协调者是否把另一重复的思想写进一段普通文字。这项限制已写进角色规则，不把模型的正确选材假称为硬编码保证。

### 写入与推进

科学家用 `state.append` 写 turns，再用 `state.set_status` 完成自己的任务，附发言引用。协调者按可信 `author.role_id`、任务、meeting_ref 和 turn_index 核验发言归属与顺序，再发布下一任务。只看到 worker 结束、空输出或任务的自报角色，不足以推进。

任务重试时，可查询自己已提交的发言并完成原任务；不得因为网络结果未知重新制造一项写入。框架处理调用身份、实际退出、任务领取和状态同步；没有复制上游恢复账本。

科研顺序和质量检查由角色遵守提示词实现；核心强制身份、权限、引用和执行生命周期，不验证讨论观点的真实性，也不保证模型协调者永不排错顺序。

## 唯一保留的脚本：可选 PubMed Central 检索

`tools/scripts/pubmed_search.py` 只做外部科研数据获取：

1. 通过 NCBI 检索接口寻找 PMC 文献标识。
2. 获取对应 BioC 内容，提取标题及摘要或指定正文段落。
3. 返回 `{query, articles: [{pmcid, title, url, text}]}`。

脚本不读取会议记录、不写状态、不安排下一轮、不创建缓存或科研索引。调用角色把每篇实际文献拆为一个 sources 记录，另写 retrievals 保存 query/outcome/source_refs；发言引用具体来源，不引用整包 articles。合法空结果与 HTTP/解析失败明确区分。

默认角色没有暴露该工具。需要时，将 `pubmed_search` 加入相应 `characters/*.yaml` 的 tools；实例组的 tools 也必须允许。`assets/lab.json` 的 pubmed_search 及任务的 pubmed_allowed 是科研规则，不替代实际工具权限。默认无在线文献调用；测试使用受控 HTTP，不宣称实测 NCBI 可达性。

这个外部检索需要联网程序；会议发言顺序、重复隔离和原消息拼接均已改为配置，没有作为脚本保留。

## 创建和运行

```bash
python scripts/bootstrap.py
.venv/bin/python -m cordate init workspace/virtual-lab --template virtual_lab
.venv/bin/python -m cordate validate workspace/virtual-lab
.venv/bin/python -m cordate doctor workspace/virtual-lab
```

编辑 `assets/lab.json` 的议程、顺序、轮数、重复和总结依赖；若调整或增加专家身份，同时编辑相应角色 YAML 与运行提示词，确保会议使用已配置的角色。默认课题是合成信号比较，仅供机制示范，不声称已经进行实验。

确认模型和认证后运行：

```bash
.venv/bin/python -m cordate run workspace/virtual-lab
```

加 `--no-auto-drive` 可先查看工作台；该模式不会派发模型。实际执行只要求所选后端兑现普通单轮、工具和隔离能力，不再额外要求上游多消息适配的 separate_system_prompt/conversation_messages。硬限额默认 null，有限限额仍按框架能力检查。

旧 v0.16 项目的会议 schema 不自动覆盖。用新模板建立项目，需要保留的既有材料应明确导入，不能把旧 ID、权限和调度状态悄悄改写。

## 验证

`tests/test_virtual_lab_profile.py` 使用真实 Node、Runtime、SQLite 与统一工具通路，验证原文、无扩展启动、默认会议/合并/依赖材料闭环、跨重复读取拒绝、任务字段隐藏、可信作者与原生引用、完成信号权限、失败退出后新轮次、已提交回答恢复，以及 PubMed 的无状态结构化返回和错误区分。

测试执行端提供受控科研发言和协调决定，没有调用付费模型。它验证配置能表达流程以及权限边界，没有把测试脚本的协调逻辑当作运行期隐藏控制器。

## 触发配置与单项输入

`agents.yaml` 的 `triggers` 按 turn_tasks 中的 role 选择发言角色，每条发言任务产生一个对应角色的全网处理名额。会议发言顺序由 coordinator 发布的具体任务表达；同时存在多条任务时，本地容量限制实际并行数量。

实例启动时只注入其绑定来源记录的可读字段；隐藏的来源指针和其它任务不会进入初始输入。记录范围使用 `bound_record`，字段选择直接复用角色的 read 权限，无须另写触发输入模板。其它材料仍按角色权限读取。角色文件不再包含 activation 或重复的触发规则。

触发在记录进入匹配条件时登记；重复扫描、重启和同步不会重新派发同一次事件，离开后重新进入可产生新事件。现有角色通过 `task_completion.status_in` 判断自己的任务结束，已确认退出但任务仍未完成时继续下一轮。触发条件不再兼任实例结束条件。上述名额属于全网；本节点 `max_concurrent` 只控制承接容量，执行前仍须通过模型和共同授权检查。

## 科研产物与结案

turn_tasks 和 meetings 的 done 均要求 evidence_refs。发言者先保存 turns，再以其引用结束绑定任务；协调者先保存总结索引，再以其引用结束会议。引用非空和可访问由程序检查，产物内容和任务是否相符仍由角色核验。

旧版 sources 的 articles 数组不再是当前结构。新版本每篇文献/片段一条 sources，原检索词及查询结果进入 retrievals，空结果/失败不创建伪造来源。网络工具的返回格式仍是 {query, articles}，它只获取数据，不写状态。locator/version/retrieved_at 只填真实取得的信息，未取得可省略；摘要和全文片段明确区分。


首次冻结会议前，coordinator 必须将议程与 project.yaml 的实际问题核对；不把内置弱信号示例当成新题答案。若只是新题替换了样例，先以相同科学身份和会议方法形成相关议程，再建立不可变计划；已开始的会议不因资产编辑而静默换题。

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
