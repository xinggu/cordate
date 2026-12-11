# Danus / Pharos：原生科研状态协议

所有运行操作使用本框架 state.*。原项目契约与源码保留在 prompts 原文及 assets/upstream，供对照；其中的文件目录、MCP/CLI、服务与工具名不是当前执行接口。科研方法保留，数据操作按本协议。

## 每轮输入

main 读取实际题面、OPERATOR.md 与用户消息；worker 读取实际题面及其分配指导，helper 读取绑定问题。主控偏好和普通用户消息不直接注入其它科研角色，必要指令由 main 持久写入分配/专家指导材料。verifier 只接收绑定候选/复查请求、正式前提、词表与出处，不读取项目题面、主控偏好或普通用户消息；Pharos 另读明确的禁用出处指导，它不构成数学前提。main/worker 查询相关正式 facts、共享 global_memory、sources 和 glossary；worker 同时读取本人候选的当前版本和 review_feedback，包括兄弟研究者的失败教训。global_memory 是发现与判断，不是真理；local_memory 是 instance_private list，只供本人保存粗稿。query 应筛选、选字段并分页，再用 get 读必要全文，不扫描整库替代检索。

assignments 按 created_at 降序，选取 assignee 为当前实例 ID、workers 或 * 的最新适用记录。Danus 另读 global_memory 的 master_guidance；Pharos 的完整战略通过 assignments 传给 worker，不把 main 的检查点作为 worker 输入。无任务或已完成局部任务时，主动选择服务于固定主问题且不重复已知死路的方向。

## 符号与词表：使用、引入、回流

每次证明和审核都检查全部非通用符号：当前事实 definitions ∪ 所引前提的 definitions ∪ 已接受项目 glossary ∪ Danus 通用词表。通用名称仍需在正文说明范围与角色。先按 symbol/namespace 查询并读确切定义；不能同名暗换概念。

- Danus 的 universal glossary 在每轮 required_assets 中直接提供，不需要新增工具。项目 GLOSSARY.json 是 main 的必读种子：非空时逐条查重并向 glossary 提案，{} 是合法空种子，不代表运行词表不再使用。
- 新事实的 definitions 对应原 glossary_introduces，保存新引入的项目记号和完整定义。Pharos 仅登记长期共享记号，局部变量、指标与一次性对象在 statement/proof 中定义；不要把词表变成变量清单。
- 原项目 factgraph.add 接受事实后调用 _merge_glossary。这里由 verifier 在事实晋升 committed 后，将其 definitions 用 state.append 登记到 glossary，source_refs 指向该事实。同符号、同语境、同定义复用已有记录；冲突反馈，不静默覆盖。登记定义不额外证明存在、唯一或性质。
- 因此不要求每个新事实先另跑一次“定义审批”。独立公共定义也可以 state.propose 到 glossary，接受后才引用。后续事实的 glossary_refs 保存实际用到的 accepted 定义精确引用；普通发现的 definitions 同样解释新符号。
- 若事实已晋升而登记被执行中断，main 每轮检查 accepted facts.definitions 与 glossary 的缺项，提交带事实 source_refs 的缺失定义候选，由同一 verifier 恢复登记。此恢复是角色职责，不是隐藏同步器。

## 当前提案权限与 API

材料有 read / write / propose 三类权限。worker 对 facts/glossary 只有 read+propose，没有直接写权；main 只可提案 glossary，并用 recheck_tasks 请求已有事实处置。每个审核实例按绑定记录行使正式写权，不同审核任务可并行处理。审核实例只读取审核所需材料，研究记忆、任务指导、helper 意见和其他实例的私有笔记均不在其读权范围内。源码、模型政策和本轮绑定由框架检查。

新增事实直接向目标材料提交，不再有 proposals 列表或 target_material/candidate 包装：

```json
{"material":"facts","entry":{"record_type":"node","domain":{"statement":"完整命题","proof":"完整证明","predecessors":[],"definitions":{"S_M":"完整定义与参数范围"},"glossary_refs":[],"source_refs":[]}}}
```

调用 state.propose，entry 不传 status。回执 committed 只表示候选已保存为 record_state=proposal/status=pending，不是正式事实。query 默认只列正式材料；查候选时显式 where={"record_state":"proposal"}。提交者可读自己的候选，受触发绑定的审查者读本项候选及材料中的正式前提；不把所有 pending 证明注入审核会话。

审核顺序：逐条证明 → 前提、符号与出处 → 完整报告。review_feedback 保存 proposal_ref、proposal_revision、outcome、reason、summary、critical_errors、gaps、undefined_symbols 和 repair_hints。错误/缺口数组每项保留位置与问题；空数组表示实际检查未发现。只有零错误且零缺口才通过。

- 通过：先追加报告；再 state.set_status(material=facts,id=绑定候选,status=verified,expected_revision=已审 proposal_revision,reason=理由,evidence_refs=[报告])。核心原子晋升同一记录，正文与作者保持，ID 不变，不再复制一条 facts 或添加 proposal_ref。随后完成词表登记，再结束该轮。verifier 的 task_completion.after_round: true 允许该轮完成交接后再退出，避免晋升立即触发中断；显式停工、项目完成和限额仍生效。
- 独立定义：同样先报告，将绑定 glossary 候选设为 accepted；也是同 ID 晋升。
- 驳回/修订：保存 matching outcome 的报告，再将绑定候选设为 rejected/needs_revision，附 reason/evidence_refs 和实际 proposal_revision。候选仍是 proposal。修订者 state.propose(material=原材料,id=原ID,expected_revision=当前proposal_revision,entry=完整新稿)，保留同 ID 的版本历史并产生新审核事件。不能用旧报告审批新稿；旧版本由通用修订历史保留。
- 服务失败或未知写入不是科学裁决。沿原调用/operation 查询，不制造第二条效果。反馈已写入而候选仍 pending 时，核对同 revision 报告和当前状态后继续，不能仅凭“correct”终局文字宣布写入。

accepted 的 outcome 对事实对应正式 verified，对定义对应正式 accepted。报告有效、字段齐全不证明科学上正确；角色仍负责独立性、完整性及引用对应。代码强制权限、身份、schema、直接引用条件、候选版本、原子晋升和执行准入；没有符号正则服务、形式证明器或跨材料科研事务。

## 正式事实、定义和出处的修正

正式记录不能用 state.propose 原地改写。main/worker 向普通 recheck_tasks 追加 source_ref、reason、已知 affected_refs；可指定 action=replace/invalidate/set_status、替换 candidate 或 requested_status。main 的字段上限不允许提交新证明。verifier 审查后以自身权限操作真实目标并保存 recheck_reports，再以报告和实际处置引用关闭任务。新证明必须独立审查，不因“复查完毕”自动 verified。

facts 是原生 graph。predecessors 是实际依赖的完整声明；graph_links 在网页从该引用字段派生 incoming 显示关系，不写入实际 edge；state.query 的 relation 仍只查询实际 edge。无需为了网页重复提交依赖边，影响检查以引用字段递归为准。手写 supports 边只表达额外关系，不能替代 predecessors。查影响同时查询 domain.predecessors contains 引用、glossary_refs、source_refs 与相关图关系，并分页递归直到完整闭包。例如：

```json
{"material":"facts","filter":{"domain.predecessors":{"contains":{"material":"facts","id":"实际前提ID"}}}}
```

使用事实前检查 record_state=active/status=verified 及全部依赖。新写入的直接 predecessors 必须 active/verified，glossary_refs 必须 active/accepted；已有后继不会自动级联变更。失效定义保留旧版本；复查明确标记受影响事实 needs_review 或作废。科学消费者不能仅凭尚未更新的 verified 标签继续使用失去依据的结论。

sources 保存真实书目、出处版本、位置及所读内容。未知元数据省略，搜索片段不冒充全文。纯书目更正追加 corrects/correction_reason，不改变 facts ID 或证明；改变定理条件或实际科学依据时发布复查任务。

## 共享判断、辅助探索与完成

global_memory 的 unverified/supported/challenged/refuted/withdrawn 是判断生命周期，正文不改，状态变化附理由与所需证据；worker 只改本人记录，main 可整理共享判断。这些状态都不是事实 verified。旧死路依据被推翻应明确更新并重新评估路线。

main 用 helper_tasks 发布有界 question/purpose，helper 在新会话保存 unverified 的 helper_results，回执 committed 后才以该结果引用把绑定任务设 done。helper 无 facts 写入/提案权，不嵌套派发；其建议需要 worker 证明和 verifier 审查才能成为事实。Danus 的 helper 同样禁止任何数学计算。

Pharos 保留 route_board、每轮 worker_reports、expert_guidance 与 checkpoints 的科研分工。worker 在自己的主题中逐轮追加报告，main 按该 worker 的作者身份读取最新报告再改派任务；专家原话与忠实摘要持久保存，禁用出处传给 verifier；检查点自包含、一次追加、只读最新，worker 没有检查点阅读权。具体九节内容见 native_main。

只有 main 可写 project_status completion，必须引用覆盖全部题面的有效 facts，并检查定义、出处、依赖和未结束复查。任务结束、执行退出与项目完成是三件事；论文服务和对外发布没有因此启用。

## 实际工具与执行边界

普通轮次和任务触发由框架运行。main 每轮做控制复盘、恢复或重大变化时做宏观审计；未装载原 clock/Goal 守护进程，不宣称严格复现 30 分钟/4 小时唤醒时序。所有判断和记录都可在本框架状态界面查看。

search_arxiv_theorems 是可选真实 Matlas HTTP 检索。未配置/失败返回错误，不表示没有相关文献，通用下载和论文正文阅读直接使用执行端实际提供的原生能力，不在方案内另封装工具；检索片段不能替代正文，读取不可用时如实记录缺口。

Danus 禁止程序数学，包括微小例子。Pharos 只有 worker 的 custom.polynomial_probe 提供精确有理多项式展开、点值与有限网格，不是上游任意计算后端；每次先定义问题，保存真实输入输出和局限到 computations。有限证据不能替代全域书面证明；verifier 不运行计算。
