# 科研案例优先使用原生状态与配置

## 设计边界

科研案例负责表达研究方法：有哪些角色，怎样选问题，如何提出猜想，如何审查，何时重新证明，以及什么证据可以支持完成。事实、笔记、任务、反馈、讨论、引用和研究结果使用框架已有的 graph、list、message board、记录引用及权限。

所有参考案例都以同一规则制作：优先把全部科研状态和工作交接映射到本框架。这些案例均不加载 deployment.extensions。当前权限为 read/write/propose；先审后入用目标材料的通用提案，科研请求与多阶段审核仍用普通材料，不部署上游审批服务。

本项目的核心是把繁杂科研流程转为简单文件和角色配置。原生数据表达与任务能力已经足够时，不能因上游的类、数据库、消息格式或展示方式而引入脚本。研究者使用本项目自己的网页。未来适配遵守 [profile-adaptation.md](profile-adaptation.md) 和根目录 AGENTS.md。

只有现有配置确实不能执行的真实科研操作才用普通工具，例如外部检索或数值计算。工具不同时接管数据存储、调度、上下文拼装和展示。

## Danus 和 Pharos 的事实图

| 科研概念 | 框架原生表达 |
| --- | --- |
| 已审查事实 | `kind: graph`，事实正文与证明为项目字段 |
| 前提依赖 | 原生图关系和 `record_ref` |
| 猜想与候选结果 | facts/glossary 内 proposal 记录，或未经审核的研究记忆 |
| 共享记忆 | 普通共享 list |
| 私有草稿 | `scope: instance_private` 的 list，仅所属实例访问 |
| 审核任务 | `agents.yaml.triggers` 匹配 pending 候选，`roles` 指定审核数量 |
| 审核互斥 | 角色 `project_concurrency_limit: 1` |
| 驳回与修订意见 | 普通 review_feedback list，结案时用 reason/evidence_refs 关联 |
| Pharos 路线与研究指导 | 共享 list/message board，按角色权限读写 |
| Pharos 辅助研究 | 共享任务触发 helper，产出保存为研究建议 |

研究者用 state.propose 直接提交到 facts/glossary；审核者先保存包含 proposal_revision 的完整反馈，再 state.set_status 原子晋升同 ID（facts: verified，glossary: accepted），没有复制结果和 domain.proposal_ref。退回修订用同 ID 和当前版本，旧报告不批准新稿。接受后由 verifier 把事实 definitions 回流到共享 glossary，source_refs 指向事实。新事实可以直接引入定义，无须每次先另审词表；通用符号与局部变量仍按上游约定处理。

候选隔离、版本与正文不变由核心保证；符号完整性、零缺口判断、不自审、词表登记和依赖复查是角色责任。main 恢复轮次补查缺失登记，不存在隐藏索引同步器。Danus/Pharos 原契约的大部分科学段落已恢复；具体差异和验证见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。

Danus/Pharos 的 verifier 已绑定共同 `reviewer_models`，在启动审核前检查所选模型、执行来源和所需能力，取得共同执行授权才开始。本地实例设置不能放宽共同名单；这不是等审查输出产生后才检查。详见 [执行准入](execution-admission.md)。

事实撤销使用原生状态作废和依赖查询。依赖引用数组是完整声明，graph_links 在网页从 predecessors 派生显示关系；state.query relation 仍只查实际 edge，引用字段查询用于完整依赖；审核者同时查询关系与引用数组，检查受影响后继并安排重新审查；当前配置没有自动级联撤销程序，不能把这项旧实现能力描述为已自动保留。依赖有效性是科研审查规则的一部分。

可选外部定理检索仍是科研工具，脚本放在配置的 `tools/scripts/`。普通事实和记忆管理不依赖它。

## Xean 的原生材料与科研角色

Xean 保留探索、协调、来源检查、正确性检查、完成条件检查，以及“提取命题 → 盲证明 → 重构比较”的研究方法。四类检查由相应角色完成，同一审查尝试的检查和依赖由协调者依据明确规则综合。

| 内容 | 原生材料和角色 |
| --- | --- |
| 研究笔记及依赖 | notes graph |
| 候选与审查尝试 | 普通 proposals list；review_tasks 保存相应检查任务 |
| 来源、正确性、完成条件、重构结论 | checks list |
| 给盲证明者的精确任务 | 独立 proof_tasks，只放命题和准许前提 |
| 独立构造的证明 | proofs list |
| 接受的成果与项目完成 | 普通候选、事实图写入、报告引用和明确完成状态 |

证明角色不能读取 notes、checks、review_tasks 中的原证明与报告。盲证明输入由独立材料和字段权限控制，普通 `state.get/query` 也不能绕过这层隔离。没有额外的 `read_notes` 或 `submit_*` 数据接口。

命题提取不忠实时，创建新任务、新盲证材料和新比较；仅对尚未完成的任务去重，旧 READY 或纠正报告不能算作新证明。失效事实由 explorer 追加普通 invalidate 候选，target_ref 指向事实；coordinator 按独立证据核对后调用普通作废接口，用 reason/evidence_refs 关联候选、报告与实际目标。禁止自审属于协调角色的科学规则。

原来由 Python 接受器逐项计算的科学条件，现在由 coordinator 的提示词明确规定并执行。框架硬性检查身份、权限、任务绑定、有效状态引用以及必需结案字段；它不保证模型对“四项检查是否充分、论证是否正确”的判断永远正确。此版本保留科研方法，不宣称逐指令复现原调度器和确定性策略函数。

Xean 的 coordinator 及相关检查/盲证角色绑定共同模型政策，同样遵循执行前准入。它们的科学判断依据与状态权限各自保持明确，不由型号标签替代独立检查。

## 通用触发与绑定记录权限

所有案例的触发规则集中在 project.yaml.triggers，使用 material、where、roles 三项表达来源、条件和全网数量。角色仅保留科研职责、权限、执行与 task_completion；本机用实例组 max_concurrent 提供承接容量。详见 [triggers.md](triggers.md)。

任务角色可以使用相同的通用记录范围：

```yaml
permissions:
  read:
    proposals:
      records: bound_record
  write:
    proposals:
      records: bound_record
      actions: [set_status]
```

`bound_record` 从共享的可信执行准入记录中取得 `task_ref`。必须匹配当前 node、role、instance、execution，并且执行尚未结束；模型不能通过工具参数另选绑定。它可用于审核者只读取当前候选、helper 只读取自己的任务、盲证明者只读取当前 proof task。

触发初始输入也使用有效读取权限投影，只包含这条来源记录。对来源材料的可信绑定继续约束工具查询，不能通过另一记录 ID 扩大范围；额外事实、文献或结果材料按角色权限开放。来源退出最初匹配条件不自动停止所有处理者，结束仍由配置的任务终态或轮次控制决定。

公开的只读 author 另包含可信 role_id 和 node_id，供协调者核验检查究竟由哪个角色产生；这些信息来自 Principal，模型不能自填或修改，也不扩大权限。旧记录缺失角色时不能猜测补齐。

角色、实例和字段范围仍取交集。某实例添加 `records: all` 不能扩大角色已有的 `bound_record` 范围。没有有效准入或已确认结束的执行没有这种访问权限。

## Aletheia

生成者、验证者、修订者各自通过绑定任务或候选读取本次输入。通过的证明与未解决的缺口分别归档。[案例配置](../examples/aletheia/README.md)

## Virtual Lab、STORM 与 SciAgents

| 案例 | 原生状态与角色负责 | 保留普通工具 |
| --- | --- | --- |
| Virtual Lab | 会议顺序、发言、独立重复、批评修订、总结与合并；绑定任务提供允许上下文 | 可选 PubMed Central（PMC）HTTP |
| STORM | 视角、问题、检索记录、来源、材料选择、提纲、章节、引文映射和稿件核验 | 可选 SearXNG HTTP |
| SciAgents | 图谱导入、路径选择、七字段假说、七项扩展、批评、建模与实验建议、报告 | 无 |

这三个案例新增或使用普通模型协调角色来发布原生任务。没有 Python 状态控制器、独立来源索引、原消息构造器或 UI 数据模型。运行器负责真实执行事实，科研角色通过 state.* 显式保存输出。

Virtual Lab 与 SciAgents 的阶段角色只读取绑定任务中的必要输入和自身输出。STORM 完整来源库由 coordinator 选材，科学角色只见本次 evidence_text 与来源元数据；前序研究结果按任务选入输入；角色不能因为知道一个别人的结果 ID 就读到正文。上下文文字是否忠实来自协调角色的科学责任，记录/字段越权由框架拒绝。

STORM 的 [1] 等编号只是稿件显示，真实出处是原生来源引用；模型须核验语句是否被材料支持。SciAgents 图关系使用原生 graph，固定七字段由 YAML 检查；选择研究路径不再冒称执行旧 BFS。原界面的状态展示、文章阅读或图布局不移植。

模型协调与重试可能增加调用。Virtual Lab 默认十四发言、SciAgents 十二阶段仅说明科学步骤，不是总模型调用数量。原始方法与提示词保留，当前调度与消息顺序不宣称和上游程序逐指令等价。

## 原始材料和已有项目

上游原提示词、源码、技能、许可和来源清单继续保留。所有这些案例的运行提示词明确适配为原生状态操作，避免要求模型调用已删除的上游 CLI 或工具。原文归档不作为可执行组件自动加载。

新模板通过原有 `init --template` 创建。旧版项目目录不会自动变为新 schema；需要切换时，应按新模板建立项目并明确导入需要保留的科研记录。框架不会替用户把旧状态的 ID、权限和审核证据悄悄改写成另一套结构。

实际配置、权限闭环和验证结果见各案例 README 与 [验证报告](verification.md)。

## 科研信息的版本和失效

公共词表不只停留在静态资产；独立 glossary 保存项目定义版本。独立 sources 承载出处和 corrects 勘误，facts 用引用连接，纯书目修改不改变事实身份。global_memory 判断状态与 facts 的数学状态区分。失效前提通过普通 recheck_tasks 与同一审核角色交接。当前直接引用条件及准确保证见 [research-state-repairs.md](research-state-repairs.md)。


二次原项目核对还恢复了 Xean 的任务化交替、默认10科学轮次、协调者提名与外部核验凭据；检查角色只读绑定原文包及引用元数据。STORM 的原默认参数、无视角分支、通过执行端真读相关目录、每阶段输入以及导语/去重相同输入已重新对齐。Danus/Pharos 主控续接会话，其它角色冷启动，主控偏好不注入科研判断；论文正文读取复用执行端原生能力。详情见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。
