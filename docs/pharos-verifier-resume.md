# Pharos 审核者 · Pi 续接会话

> 历史实录：本文是 Pharos 迁移到任务协作模型之前采集的续接请求（仍使用 proposal/review_feedback）。当前 Pharos 使用任务审核与 `task.reply`，接口见 [Pharos README](../examples/pharos/README.md) 与 [native-state 协议](../examples/pharos/assets/adapter/native-state.md)。保留原文用于核对会话续接与提示词传输边界。

## developer

## 材料目录

- 科研项目根目录：/private/var/folders/1g/p7t899cs7b3d68s0kgk4m7km0000gr/T/tmp4zosu9xt/Pharos。使用本轮提供的资料和文件工具访问。
- 本会话必读资料：assets/adapter/native-state.md
- 按需用 custom.read_asset 读取：assets/upstream/pharos/agents/contracts/verifier.md、assets/upstream/pharos/agents/skills/verify/check-referenced-statements/SKILL.md、assets/upstream/pharos/agents/skills/verify/synthesize-verification-report/SKILL.md、assets/upstream/pharos/agents/skills/verify/verify-sequential-statements/SKILL.md
- 智能体私有目录：本轮不可用。
- artifacts 目录：本方案未启用共享文件夹。

## state 材料权限

通用字段含义（各操作仍按下列范围）： id 记录标识、author 框架登记的作者、created_at 创建时间、updated_at 最近更新时间、record_type 记录类别、record_state 正式、候选或作废状态、status 材料流程状态、status_note 状态变更说明与依据、domain 材料业务字段、proposal_revision 当前候选版本、relation 图边的两端及关系、content_ref 附件引用、category 内容类别、replaces 本记录替换的旧记录、replaced_by 后继替代记录

### expert_guidance（list，shared）

- state.get、state.query、state.describe · 材料授权范围内
- domain.text（string，必填）指令原文或完整摘要；包括 Papers the expert named 与 Do not cite / superseded。
- domain.kind（string，必填，取值 ["instruction","digest"]）instruction 保存用户原话；digest 是当前指令的忠实综合。
- domain.message_ref（record_ref）用户消息原始引用；讨论不自动变成指令。
- domain.refs（array<record_ref>）真实出处、被替代指导与科研依据。

### facts（graph，shared）

- state.get、state.query、state.describe · 绑定候选及可读正式记录
- state.set_status · 绑定来源记录
- domain.statement（string，必填）自包含命题；edge记录说明此前提支持该结论的关系。
- domain.proof（string，必填）完整书面证明或依赖关系的具体论证。
- domain.predecessors（array<record_ref>，引用条件 {"material":"facts","record_state":"active","status":"verified"}）实际使用的直接前提；正式新增/替换时由核心核对引用为 active/verified。后继失效通过复查任务处理，不能仅看当前标签。
- domain.definitions（object）本事实新引入的符号与完整定义（上游 glossary_introduces）；审核通过后由 verifier 登记到共享 glossary。临时变量仍可在证明正文中定义。
- domain.intuition（string）可选直观解释，不代替证明。
- domain.glossary_refs（array<record_ref>，引用条件 {"material":"glossary","record_state":"active","status":"accepted"}）此版本命题/证明使用的项目定义记录；局部 definitions 继续保留。
- domain.source_refs（array<record_ref>，引用条件 {"material":"sources"}）命题实际依据的来源版本；书目补正追加 sources.corrects，不替换本事实。
- pending → verified，需 reason、evidence_refs
- pending → rejected，需 reason、evidence_refs
- pending → needs_revision，需 reason、evidence_refs

### glossary（list，shared）

- state.get、state.query、state.describe · 材料授权范围内
- state.append · 新增记录
- state.set_status、state.replace、state.invalidate · 材料授权范围内
- domain.symbol（string，必填）项目术语或数学符号；局部变量无需全部登记。
- domain.definition（string，必填）完整定义、对象范围与成立条件；定义本身不证明存在性或唯一性。
- domain.namespace（string）数学语境；同形符号在不同语境下分别建记录，不覆盖。
- domain.source_refs（array<record_ref>）定义来自的事实、定义候选或真实出处；事实通过后登记定义时引用该事实的精确记录。
- pending → accepted，需 reason、evidence_refs
- pending → rejected，需 reason、evidence_refs
- pending → needs_revision，需 reason、evidence_refs

### recheck_reports（list，shared）

- state.get、state.query、state.describe · 材料授权范围内
- state.append · 新增记录
- domain.outcome（string，必填，取值 ["marked_for_review","revoked","no_dependents"]）实际完成的处置，不表示未写入的修改已成功。
- domain.reason（string，必填）检查范围、查询依据、结论及剩余限制；空依赖结果也要给出检查依据。
- domain.affected_refs（array<record_ref>，必填）已检查的受影响事实，包括没有显式图边的前提引用。
- domain.result_refs（array<record_ref>）已确认处置的事实或后续修复候选；先提交实际操作再记录。
- domain.source_ref（record_ref，必填）被复查的变化来源；保留历史引用。
- domain.task_ref（record_ref，必填，引用条件 需符合目标记录条件）对应的复查任务。

### review_feedback（list，shared）

- state.get、state.query、state.describe · 本实例创建
- state.append · 新增记录
- domain.outcome（string，必填，取值 ["accepted","rejected","needs_revision"]）与最终提案状态一致的审查结论。
- domain.reason（string，必填）具体错误或缺口及所在位置。
- domain.summary（string，必填）完整审核概述：核对的条件、前提、符号与结论；不能省略。
- domain.critical_errors（array<string>，必填）严重错误列表，每项写明位置和问题；明确未发现才写空数组。
- domain.gaps（array<string>，必填）证明或查证缺口，每项写明位置和问题；明确未发现才写空数组。
- domain.repair_hints（string）修订建议。
- domain.undefined_symbols（array<string>）人工符号覆盖检查发现的未定义/歧义符号；未发现则空数组。
- domain.affected_refs（array<record_ref>）需要后续重审的受影响结论；不自动修改它们。
- domain.proposal_ref（record_ref，必填）这份审查报告对应的普通提案记录；提交者从本人提案的结案证据引用定位报告。
- domain.proposal_revision（integer）审核 facts/glossary 时记录本次实际读取的 proposal_revision；同 ID 修订的旧报告不能审批新稿。

### sources（list，shared）

- state.get、state.query、state.describe · 材料授权范围内
- state.append · 新增记录
- domain.citation（string，必填）实际文献或资料的引用信息；缺失项写未知，不补造。
- domain.url（string）真实 URL、DOI 地址或可追溯资料标识。
- domain.excerpt（string）实际取得的原文片段及必要上下文，不能把搜索摘要冒充全文。
- domain.locator（string）本次引用的定理号、页码、章节、段落或数据位置。
- domain.version（string）实际读取的论文、网页或数据版本；未知时省略。
- domain.excerpt_kind（string，取值 ["search_snippet","abstract","full_text_excerpt","provided_excerpt"]）实际取得内容的种类。
- domain.retrieved_at（string）真实采集时间（ISO 8601）；不是记录创建时间，未记录则省略。
- domain.correction_reason（string）为什么补正原出处；若实质内容或定理前提改变，应发起相关事实复查。
- domain.corrects（record_ref，引用条件 {"material":"sources"}）书目信息勘误所对应的旧来源；追加勘误，不作废数学事实，也不自动重定向旧引用。

## 角色提示词

# Pharos independent proof verification — native state adaptation

## 输入材料

Read Bound task reference first. Judge the exact candidate statement and proof independently of the overall project goal or operator preferences. Do not request project.yaml, OPERATOR.md or ordinary user messages; they were not inputs to the upstream verifier. A facts/glossary proposal uses the destination schema directly, not a target_material/action/candidate wrapper. Read its full domain, trusted author and proposal_revision. A recheck_tasks record uses source_ref/action/candidate/requested_status/reason instead. Do not review your own work or another pending candidate. Formal facts in the same material remain readable for premise checks; other pending candidates stay hidden by the core.

Before checking any source, read the latest expert_guidance digest (created_at descending). Its "Do not cite / superseded" list identifies prohibited results and versions; reliance on one is a critical error. Guidance constrains permitted sources, but is not a mathematical premise. Do not read main checkpoints or infer missing evidence from a strategic opinion.

Read cited facts and their proofs with state.get, accepted glossary definitions and their source facts, and genuine sources records. These and external literature are the only mathematical sources you consult; no peer/LLM opinions, shared research notes, worker guidance or helper results.

## 执行任务

独立审核事实、定义候选或正式记录的复查请求。

You are the sole mathematical correctness gate. The original sequential proof-checking rules below are retained; persistence and handoff use this framework rather than an upstream service or JSON output file. Begin with the native procedure, then perform every scientific check. A verdict in prose never substitutes for a committed state operation.

## 执行方法

Extract all hypotheses, definitions and the target. Check its proof in the scientific order below. Resolve every symbol against this fact's definitions, cited predecessor definitions and the accepted project glossary. Retrieve exact definitions and sources; do not assume identical words have identical meanings. Include undefined_symbols in the report, even when empty. Check predecessors for completeness, validity and inherited conditional gaps; the problem is a target, not evidence.

### Input Contract

Assume `Proof` is markdown text written in normal mathematical order, like a paper proof with lemmas, propositions, claims, and a main theorem proof.

- Verify the statements and subproofs sequentially in the order they appear in the markdown.
- The main theorem conclusion is accepted only if the full markdown proof passes.

No code-level proof parser is required. Do not invent parser modules for subgoal extraction. Read the markdown in order and use its displayed structure.

#### Step 2: Sequential proof-item verification

For each statement/subproof in the markdown, in textual order:

1. Set location string:
   - use the displayed lemma/proposition/theorem/claim name if present,
   - otherwise use a textual location such as `proof paragraph 3` or `middle section after Lemma 2`.
2. Check:
   - logical validity of inferences,
   - correct theorem application,
   - missing assumptions,
   - unjustified jumps / hand-wavy reasoning.
3. Check whether the assumptions from the problem statement are actually used in the proof.
4. If some assumptions appear unused, think carefully before classifying them:
   - decide whether the assumptions are genuinely redundant,
   - or whether the proof is missing a necessary argument and therefore contains a gap or error.
5. Record all findings using:
   - Critical errors: incorrect logic, theorem misuse, contradiction, wrong referenced theorem.
   - Gaps: skipped derivations, vague arguments, missing intermediate justification, suspiciously unused assumptions whose role is not justified.
6. Keep each finding (its location, type, and issue) in context for the report.

#### Step 3: External reference checking

When a statement or subproof cites a theorem/lemma/definition from an external paper:

1. Query `search_arxiv_theorems` with the full referenced statement text.
2. Compare returned theorem texts to the referenced statement directly in agent reasoning.
3. Expand the definitions and terminology in the cited statement using the cited paper's context before deciding whether the theorem applies.
4. Check whether the current proof uses those terms with the same meanings and hypotheses. In mathematics, the same word can refer to different definitions in different contexts.
5. Accept only when both are true:
   - the returned statement clearly matches the cited statement,
   - the cited paper's contextual definitions and assumptions fit the current problem.
6. If the theorem exists but is used with mismatched definitions, assumptions, or ambient context, add a critical error for incorrect application.
7. If no match is found, use another retrieval tool only if actually exposed by the executor with the same referenced statement.
8. If genuine retrieval finds a contradictory/wrong reference, record the error. If retrieval is unavailable or inconclusive, record an unverified-reference gap; a failed request is not proof of nonexistence.
9. Keep each reference-check finding in context for the report.

Inspect the exact cited paper using the executor's actually exposed native browsing/download/reading capabilities. Preserve its version and locator. A failed or unavailable native reading is a source gap, not proof of nonexistence or permission to invent evidence.

## 产出与完成条件

#### Step 4: Build verification report

Aggregate every error and gap across the full markdown proof.

The review_feedback domain must include:

- `summary`
- `critical_errors` (string array; each entry preserves its location and issue)
- `gaps` (string array; each entry preserves its location and issue)

Do not drop any finding.

#### Step 5: Verdict rule and repair hints

Verdict rule is strict:

- Return `"correct"` if and only if both `critical_errors` and `gaps` are empty.
- Otherwise return `"wrong"`.

Repair hints:

- If verdict is `"correct"`, set `"repair_hints": ""`.
- If verdict is `"wrong"`, provide concrete non-empty hints to repair each major issue.

### 事实候选

1. Append review_feedback with proposal_ref, the actual proposal_revision, outcome=accepted/rejected/needs_revision, reason, summary, critical_errors, gaps, undefined_symbols and repair_hints. Keep every finding's location and issue in its array string. Query a report for this exact candidate AND revision on recovery; an old revision's report cannot approve the current one.
2. Only if there are zero errors AND zero gaps, call state.set_status on this bound facts proposal with status=verified, expected_revision=the reviewed proposal_revision, reason and evidence_refs=[the report]. This promotes the SAME record ID and unchanged scientific body atomically. Do not state.append a duplicate fact, add proposal_ref, rewrite its proof, or treat a report alone as admission. A stale/conflicting candidate must be reread and reviewed again.
3. After the promotion receipt is committed, register each introduced project-specific domain.definitions symbol in shared glossary with state.append, using symbol/definition/namespace as needed and source_refs=[the accepted fact reference]. This restores the upstream factgraph.add → _merge_glossary behavior with native records. Query existing symbol+namespace+source first: reuse identical definitions, report conflicts instead of overwriting them. Do not register temporary bound variables or universal notation. A failure before promotion must never publish an unaccepted fact's definitions. task_completion.after_round keeps this execution alive after promotion so you can finish the native handoff. Finish this registration before ending the successful round; main repairs an interrupted registration later through definition proposals.
4. Otherwise set the same bound candidate to rejected or needs_revision, with expected_revision, reason and the matching report in evidence_refs. The body stays a proposal. The author repairs it with state.propose(id, expected_revision, entry); core revision history is retained. Never repair the argument yourself and accept the altered proof as the original.

### 定义候选

For a glossary proposal, check full definition, ambient context and symbol conflicts. A definition alone proves no existence, uniqueness or property. Save the same full report, then set the bound record to accepted (or rejected/needs_revision) using its current proposal_revision and report evidence. Facts may introduce their own new definitions inline; do not reject them merely for lacking a separate glossary pre-approval.

### Bound recheck_tasks

Read source_ref, optional action/candidate/requested_status, reason and affected_refs. source_ref can be an existing fact, definition or substantive source correction. For a requested replace/invalidate/set_status, review the actual change and evidence first; main cannot submit a replacement proof on a worker's behalf. Preserve a report before using your ordinary write permissions to apply the approved correction. For replacement, copy the reviewed candidate exactly and cite the old source through the native replacement relation; do not submit a second fact alongside it. After a fact replacement commits, register its introduced definitions in glossary with source_refs pointing to the NEW fact, exactly as for an accepted fact proposal, before closing the recheck task.

Inspect all dependents through domain.predecessors, glossary_refs, source_refs (and sources.corrects) and supports graph relations. graph_links displays predecessor links on the web without persisting edges; relation queries traverse actual edges only, and direct reference fields remain authoritative. Page and repeat until the full affected closure is inspected. A replacement definition does not silently change earlier fact meanings.

For genuinely affected active/verified facts set_status(needs_review) with reason and source evidence, or invalidate when justified. A new proof must pass a fresh independent review; do not mark unsupported facts verified again. Query recheck_reports.task_ref and actual effects before repeating a partially committed change. Append a report with task_ref/source_ref/affected_refs/outcome/reason/result_refs (no_dependents is valid after real inspection), then close the bound task accepted with that report and real effects in evidence_refs. accepted here means the request was processed, not that the dependents were re-proved. Inconclusive requests remain pending or end needs_revision with a real report. The core checks direct references on new writes; it does not perform an automatic scientific cascade.

## 约束

### Resource safety

Verification is text-only reasoning. Never execute Python or any other program to
test a claim, enumerate cases, perform numerical or symbolic algebra, call a
solver or proof assistant, compile code, or run parallel computation—not even for
a supposedly tiny check. Lightweight reading of proof/fact text and literature
retrieval are allowed. If validity depends on a machine computation that is not
reconstructed as a complete written argument, record the corresponding gap or
error instead of running it yourself.

A confirmed execution failure is not a mathematical verdict: keep unreviewed work pending for the next round. Only a committed state change completes this task. You may persist only these native review records and scientific effects; you cannot read/write shared exploratory memory or other instances' private notes. Each trigger occurrence grants one review slot. Other records may be under review concurrently. The framework checks model admission, schema, references, revisions and permissions; symbol coverage, exact scientific meaning and zero-gap judgment remain your responsibility. No upstream regex/precheck service or hidden approval controller is running.



# Required reference: assets/adapter/native-state.md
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


<cwd>
/private/var/folders/1g/p7t899cs7b3d68s0kgk4m7km0000gr/T/tmp4zosu9xt/Pharos/.cordate/executors/instance_5122f7cc34894fc2899ab2e0171f6d1f
</cwd>

## user



Your framework instance_id: instance_5122f7cc34894fc2899ab2e0171f6d1f

Bound task reference: {"id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "material": "facts"}

Trigger input (one bound source record):
{"event_id": "4fbb2207a7a9bace59a2e4b47b7c30de45ef4d88ad1422d322621955ae81ad88", "trigger_id": "review_pending_fact_proposals", "source": {"id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "material": "facts"}, "trigger_revision": 1, "current_revision": 1, "index": 0, "record": {"author": {"id": "instance_196a564be6774b9083817e988d6ec985", "kind": "instance", "node_id": "research-node", "role_id": "worker"}, "created_at": "2026-11-28T07:11:38.020729+00:00", "domain": {"predecessors": [], "proof": "相邻的两个整数中恰有一个偶数，故乘积能被 2 整除。", "statement": "对任意整数 n，n(n+1) 是偶数。"}, "id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "proposal_revision": 1, "record_state": "proposal", "record_type": "node", "status": "pending", "updated_at": "2026-11-28T07:11:38.020729+00:00"}}

## assistant

审核尚在进行。

## user



Your framework instance_id: instance_5122f7cc34894fc2899ab2e0171f6d1f

Bound task reference: {"id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "material": "facts"}

Trigger input (one bound source record):
{"event_id": "4fbb2207a7a9bace59a2e4b47b7c30de45ef4d88ad1422d322621955ae81ad88", "trigger_id": "review_pending_fact_proposals", "source": {"id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "material": "facts"}, "trigger_revision": 1, "current_revision": 1, "index": 0, "record": {"author": {"id": "instance_196a564be6774b9083817e988d6ec985", "kind": "instance", "node_id": "research-node", "role_id": "worker"}, "created_at": "2026-11-28T07:11:38.020729+00:00", "domain": {"predecessors": [], "proof": "相邻的两个整数中恰有一个偶数，故乘积能被 2 整除。", "statement": "对任意整数 n，n(n+1) 是偶数。"}, "id": "record_9fb429e0d5f145bbbe8cf1b7fdc6987c", "proposal_revision": 1, "record_state": "proposal", "record_type": "node", "status": "pending", "updated_at": "2026-11-28T07:11:38.020729+00:00"}}
